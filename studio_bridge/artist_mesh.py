"""Artist quad mesh (operation ``artist_mesh``): a clean all-quad mesh of a rigged character for an artist to take on
(UVs, texturing, sculpt), the way a retopology artist hands it over. Weights and texture transfer: a later stage.

Pipeline (every size from one quad cell c = sqrt(A / N_CELL), A = area of the model's outer surface):
  1. prep (Blender): rest-pose mesh, bone segments and parents from the rig             tools_artist/prep_model.py
  2. watertight solid: generalized winding number > 1/2 on a grid of c/8, marching cubes  tools_artist/wn_solid.py
  3. crevice closing, part-aware: SDF closing by r = c/2 (OpenVDB, as Houdini VDB Reshape "Close"), filler kept
     only where both sides belong to one bone or a parent/child pair, parts labelled by distance inside the body
                                                tools_artist/close_vdb.py, geolabel.py, close_mask.py
  4. voxel remesh at c/4 (Blender / OpenVDB), main body                                 tools_artist/voxel.py
  5. joint rings (elbow, wrist, knee): plane across the bone through the pivot, cut on the dense surface
                                                                                        tools_artist/rings3.py
  6. CGAL isotropic remesh at edge c/1.5 with the ring edges constrained                tools_artist/cgal_rings3.py
  7. QuadWild-BiMDF (cgg-bern/quadwild-bimdf, GPL-3.0, run as a separate program): patch layout (step 1), then the
     quantization (step 2) with its size factor searched until the quad count is the target (see quad_count)
Every step is deterministic: the same model gives the same bytes.

Checked 2026-11-25 on 4 rigged models at the same 6000 quads: joint-zone irregular vertices 17->14, 8->1, 32->9
against the same chain without step 3 (closing), 0 holes; the cape model (1300+ patches) cannot go below ~13k quads.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np
import trimesh

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(os.path.dirname(HERE), "tools_artist")
N_CELL = 10000              # quad cell for the sizes (voxel, closing, remesh): the input to QuadWild stays finer than
QW_CELL_RATIO = 10000 / 6000  # the quads; at the base factor QuadWild lands at ~0.6 x N_CELL quads (measured)
MAX_RUNS = 14               # quad count search: QuadWild step 2 runs (~7 s each on a 6k-quad model)


def _blender() -> str:
    b = os.getenv("BLENDER_BIN") or shutil.which("blender")
    if not b:
        raise RuntimeError("artist_mesh needs Blender (BLENDER_BIN)")
    return b


def _remesh_guard() -> str:
    """The fold-safe CGAL remesh (tools_artist/remesh_guard, built in the image); cgal_rings3.py reads REMESH_GUARD."""
    p = os.getenv("REMESH_GUARD", "")
    if not p or not os.path.isfile(p):
        raise RuntimeError("artist_mesh needs remesh_guard (REMESH_GUARD)")
    return p


def _quadwild() -> str:
    d = os.getenv("QUADWILD_DIR", "")
    if not d or not os.path.isdir(d):
        raise RuntimeError("artist_mesh needs QuadWild-BiMDF (QUADWILD_DIR with quadwild + quad_from_patches + config/)")
    return d


def _exe(d: str, name: str) -> str:
    p = os.path.join(d, name + (".exe" if os.name == "nt" else ""))
    if not os.path.isfile(p):
        raise RuntimeError(f"missing {p}")
    return p


def _run(cmd, cwd=None, env=None, timeout=1800, log=None, made=None):
    """made: a file the program must write; when it was written during this run, a non-zero exit is tolerated.
    WORKAROUND: the QuadWild-BiMDF 0.0.2 Windows build writes its results, then aborts at exit (code 3); the proper fix
    is our own build (Dockerfile.artist) checked by its exit code, so the tolerance applies on Windows only: on the
    server any non-zero exit is a failure."""
    t = time.time()
    r = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       errors="replace")
    if log is not None:
        open(log, "w", encoding="utf-8").write(r.stdout)
    fresh = sys.platform == "win32" and made is not None and os.path.isfile(made) and os.path.getmtime(made) >= t - 1 and os.path.getsize(made) > 0
    if r.returncode != 0 and not fresh:
        tail = "\n".join(r.stdout.splitlines()[-15:])
        raise RuntimeError(f"{os.path.basename(str(cmd[1 if cmd[0] == sys.executable else 0]))} failed ({r.returncode}):\n{tail}")
    return r.stdout, time.time() - t


def _py(script, *args, env=None, timeout=1800):
    return _run([sys.executable, os.path.join(TOOLS, script), *map(str, args)], env=env, timeout=timeout)


def _bl(script, *args, timeout=1800):
    return _run([_blender(), "-b", "-P", os.path.join(TOOLS, script), "--", *map(str, args)], timeout=timeout)


def _main_body(src, dst):
    m = trimesh.load(src, process=False)
    p = max(m.split(only_watertight=False), key=lambda x: len(x.faces))
    p.export(dst)
    return p


def _count_quads(path):
    with open(path) as f:
        return sum(1 for line in f if line.startswith("f "))


def quad_count(work, target, qw, base_cfg, log):
    """QuadWild step 2 with its size factor (scaleFact) searched until the quad count equals the target, or the closest
    count the patch layout allows. The count falls with the factor as a power law of unknown exponent (~1.5 measured,
    not the area law 2) and in jumps (up to ~64 quads): start at the base factor, next guess by the area law, then the
    secant in log-log through the bracketing pair, the geometric midpoint when the secant leaves the bracket; stop at
    the target, at a bracket narrower than the config's 4 decimals, or after MAX_RUNS. Result: the closest count
    (tie: more quads). Step 2 is deterministic, so the search and its result repeat exactly."""
    cfg0 = open(base_cfg).read().splitlines()
    s0 = float(next(l.split()[1] for l in cfg0 if l.startswith("scaleFact ")))
    qc = os.path.join(work, "qc"); os.makedirs(qc, exist_ok=True)
    seen = {}

    def run(s):
        s = round(s, 4)
        if s in seen:
            return seen[s]
        c = os.path.join(qc, f"s_{s}.txt")
        open(c, "w").write("\n".join(f"scaleFact {s}" if l.startswith("scaleFact ") else l for l in cfg0) + "\n")
        out = os.path.join(work, "op_rem_p0_2_quadrangulation_smooth.obj")
        _run([_exe(qw, "quad_from_patches"), os.path.join(work, "op_rem_p0.obj"), "2", c], cwd=qw, timeout=900,
             log=os.path.join(qc, f"l2_{s}.log"), made=out)
        n = _count_quads(out); shutil.copy(out, os.path.join(qc, f"q_{s}.obj"))
        seen[s] = n; log.append(f"quantization factor {s:.4f}: {n} quads")
        return n

    s = s0; n = run(s); lo = hi = None
    # Holes come from the patch layout (step 1), not from the size factor: on every kept run a broken layout had open
    # edges at every factor tried (necromutant 432-438 over 14 factors 2.5..36903, pixal3d ~4300 over 8) and a clean one
    # 0 at every factor. So a layout with holes at the base factor is not searched (the search ran away there: the count
    # stops falling, up to 14 runs of 5-10 min each); the caller refuses it.
    if _quad_stats(os.path.join(qc, f"q_{round(s, 4)}.obj"))[0]["open_edges"]:
        return os.path.join(qc, f"q_{round(s, 4)}.obj"), n, round(s, 4), 1
    for _ in range(MAX_RUNS - 1):
        if n == target:
            break
        if n > target:
            lo = s if lo is None or s > lo else lo
        else:
            hi = s if hi is None or s < hi else hi
        if lo is not None and hi is not None:
            if hi / lo - 1 < 2e-4:
                break
            nl, nh = seen[round(lo, 4)], seen[round(hi, 4)]
            k = math.log(nl / nh) / math.log(hi / lo)
            s_new = lo * (nl / target) ** (1 / k)
            if not (lo < s_new < hi) or round(s_new, 4) in seen:
                s_new = math.sqrt(lo * hi)
        else:
            s_new = s * (n / target) ** 0.5
        if round(s_new, 4) in seen:
            break
        s = s_new; n = run(s)
    best = min(seen, key=lambda x: (abs(seen[x] - target), -seen[x]))
    return os.path.join(qc, f"q_{best}.obj"), seen[best], best, len(seen)


def _quad_stats(path):
    V, F = [], []
    for line in open(path):
        if line.startswith("v "):
            V.append([float(x) for x in line.split()[1:4]])
        elif line.startswith("f "):
            F.append([int(t.split("/")[0]) - 1 for t in line.split()[1:]])
    edges = {}
    for f in F:
        for i in range(len(f)):
            a, b = f[i], f[(i + 1) % len(f)]; k = (min(a, b), max(a, b)); edges[k] = edges.get(k, 0) + 1
    val = np.zeros(len(V), int)
    for a, b in edges:
        val[a] += 1; val[b] += 1
    border = sum(1 for c in edges.values() if c == 1)
    return {"vertices": len(V), "quads": sum(len(f) == 4 for f in F), "faces": len(F),
            "irregular_vertices": int(((val != 4) & (val > 0)).sum()), "open_edges": border}, np.array(V), F


def _handles(path):
    """Handles (genus) of the closed triangle mesh QuadWild gets: per closed piece g = (2 - V + E - F) / 2.
    None if the mesh is not closed (then genus is not defined)."""
    m = trimesh.load(path, process=False)
    if not m.is_watertight:
        return None
    return int(round(sum((2 - p.euler_number) / 2 for p in m.split(only_watertight=False))))


def artist_mesh(in_path: str, out_path: str, params: dict) -> dict:
    target = int(params.get("quads", 6000))
    keep = params.get("_keep_dir")                       # local checks: keep the work folder
    work = os.path.abspath(keep or tempfile.mkdtemp(prefix="artist_"))   # absolute: QuadWild runs from its own folder
    os.makedirs(work, exist_ok=True)
    steps, t0 = [], time.time()
    qw = _quadwild(); _remesh_guard()
    try:
        out, dt = _bl("prep_model.py", str(in_path), work)
        prep = [l for l in out.splitlines() if l.startswith("PREP OK")]
        steps.append(f"rig read: {prep[-1][8:] if prep else 'ok'} ({dt:.0f} s)")
        mesh = os.path.join(work, "mesh.obj"); segs = os.path.join(work, "segs.txt"); pars = os.path.join(work, "parents.txt")
        orig = trimesh.load(mesh, process=False)
        # cell from the outer surface (voxel pass at diag/400, main body)
        n_cell = max(N_CELL, int(math.ceil(target * QW_CELL_RATIO)))
        d0 = float(np.linalg.norm(orig.extents) / 400)
        _bl("voxel.py", mesh, os.path.join(work, "a.obj"), f"{d0:.6f}")
        a = _main_body(os.path.join(work, "a.obj"), os.path.join(work, "a_main.obj"))
        A = a.area; c = (A / n_cell) ** 0.5; e = a.extents
        hc = max(c / 8, (np.prod(e + 4 * c) / 150e6) ** (1 / 3)); vox = c / 4; r = c / 2; edge = c / 1.5
        nt = int(round(A / (3 ** 0.5 / 4 * edge ** 2)))
        c, vox, hc, r = (float(f"{x:.6f}") for x in (c, vox, hc, r))       # the sizes as the checked chain passed them
        steps.append(f"quad cell {c:.4f} (voxel {vox:.4f}, closing grid {hc:.4f}, closing radius {r:.4f}, remesh {nt} triangles)")
        solid = os.path.join(work, "solid.obj")
        _, dt = _py("wn_solid.py", mesh, solid, f"{hc:.6f}"); steps.append(f"watertight solid by winding number ({dt:.0f} s)")
        sdf = os.path.join(work, "sdf.npz"); geo = os.path.join(work, "geo.npz"); closed = os.path.join(work, "closed.obj")
        _, dt1 = _bl("close_vdb.py", solid, sdf, f"{hc:.6f}", f"{r:.6f}")
        _, dt2 = _py("geolabel.py", sdf, segs, pars, "depth", geo)
        out, dt3 = _py("close_mask.py", sdf, "-", f"geo:{geo}", pars, closed)
        steps.append(f"crevices closed where both sides move together ({dt1 + dt2 + dt3:.0f} s)")
        for x in (sdf, geo):
            os.remove(x)
        vx = os.path.join(work, "vox.obj"); vm = os.path.join(work, "vox_main.obj")
        _bl("voxel.py", closed, vx, f"{vox:.6f}"); _main_body(vx, vm)
        # joint roles by the shape of the bone tree (any bone names); not a humanoid tree -> no rings, said in the report
        rdir = os.path.join(work, "roles")
        out, _ = _py("roles.py", segs, pars, rdir)
        human = "ROLES humanoid" in out
        if not human:
            steps.append("joint rings skipped: " + out.strip().splitlines()[-1].replace("ROLES none: ", "the skeleton is not humanoid (") + ")")
        env = dict(os.environ, SEGS=os.path.join(rdir, "segs.txt") if human else "")
        out, _ = _py("rings3.py", vm, os.path.join(work, "vring.obj"), os.path.join(work, "vring.sharp"),
                     os.path.join(work, "rc.npy"), env=env)
        rings = sum(1 for l in out.splitlines() if " ring:" in l)
        out, dt = _py("cgal_rings3.py", os.path.join(work, "vring.obj"), os.path.join(work, "vring.sharp"), nt,
                      os.path.join(work, "op.obj"), os.path.join(work, "op.sharp"), env=env, timeout=900)
        steps.append(f"{rings} joint rings, isotropic remesh with the rings kept ({dt:.0f} s)")
        shutil.copy(os.path.join(TOOLS, "qw", "prep.txt"), os.path.join(work, "prep.txt"))
        _, dt = _run([_exe(qw, "quadwild"), "op.obj", "2", "prep.txt", "op.sharp"], cwd=work, timeout=900,
                     log=os.path.join(work, "l1.log"), made=os.path.join(work, "op_rem_p0.obj"))
        steps.append(f"quad patch layout ({dt:.0f} s)")
        qlog = []
        best, got, sf, runs = quad_count(work, target, qw, os.path.join(TOOLS, "qw", "flow.txt"), qlog)
        reach = "" if abs(got - target) <= max(1, 0.005 * target) else " (the closest this patch layout allows)"
        steps.append(f"quad count {got} for {target}{reach}, {runs} quantization runs")
        stats, V, F = _quad_stats(best)
        # A mesh with holes or non-quads is a broken result by definition: the job fails, nothing is shipped. The
        # decision is the result itself (no handle-count threshold: step1x with 2 handles comes out clean); the
        # handle count only explains it. Known cause: through-holes where touching parts move apart (necromutant: 91
        # reach QuadWild). Proper fix (deferred): remove small handles by their loops (Dey et al. ReebHanTun; Wood et
        # al. 2004) before the remesh, keeping real holes.
        if stats["open_edges"] or stats["quads"] != stats["faces"]:
            g = _handles(os.path.join(work, "op.obj"))
            raise RuntimeError(
                f"No clean quad mesh for this model: the quad layout came out with {stats['open_edges']} open edges "
                f"(holes) and {stats['faces'] - stats['quads']} faces that are not quads. "
                + (f"The shape has {g} through-holes (handles), mostly where touching parts stay separate; "
                   f"the quad layout tends to break at them. " if g is not None else "")
                + "A broken mesh is not shipped.")
        quad_obj = os.path.splitext(str(out_path))[0] + "-quads.obj"
        # geometry only, as QuadWild wrote it: its header names the work folder and an .mtl that is not shipped
        with open(best) as src, open(quad_obj, "w", newline="\n") as dst:
            dst.write("# PolyLab artist_mesh: all-quad mesh (QuadWild-BiMDF)\n")
            dst.writelines(l for l in src if l.startswith(("v ", "f ")))
        tris = [[f[0], f[i], f[i + 1]] for f in F for i in range(1, len(f) - 1)]
        trimesh.Trimesh(V, np.array(tris), process=False).export(str(out_path))          # preview: same mesh, triangulated
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)
    return {"operation": "artist_mesh", "steps": steps,
            "before": {"triangles": int(len(orig.faces)), "vertices": int(len(orig.vertices))},
            "after": dict(stats, target_quads=target, quantization_factor=sf, seconds=round(time.time() - t0, 1)),
            "extraFiles": {"quads.obj": quad_obj}}       # uploaded next to the GLB: tools/<id>-quads.obj
