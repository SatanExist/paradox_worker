"""Static, independent material parts. One guarded process tree for the whole job."""
import itertools
import json
import math
import os
from pathlib import Path
import shutil
import tempfile

import numpy as np

from studio_bridge import game_monitor as monitor


def multiple(meta):
    return sum(len(m["primitives"]) for m in meta["meshes"]) > 1


def plan(meta, budget):
    """Count every draw. Reuse an instance's mesh and reserve the native minimum."""
    from studio_bridge import tools_ops as ops

    if len(meta.get("scenes", [])) != 1:
        return "scene_count"
    if any("skin" in n for n in meta["nodes"]):
        return "skin"
    if reason := ops._blender_bakes(meta, False):
        if reason in ("instances", "strips, fans, lines or points"):
            return "multi_primitive_mode"
        return "multi_primitive_unsupported_material"
    parts = []
    for mi, mesh in enumerate(meta["meshes"]):
        draws = sum(n.get("mesh") == mi for n in meta["nodes"])
        if not draws:
            return "multi_primitive_unused_mesh"
        for p in mesh["primitives"]:
            attrs = p["attributes"]
            if "JOINTS_0" in attrs:
                return "skin"
            if p.get("targets"):
                return "morph_targets"
            if "material" not in p:
                return "no_material"
            mat = meta["materials"][p["material"]]
            if mat.get("extensions"):
                return "multi_primitive_unsupported_material"
            if mat.get("alphaMode", "OPAQUE") not in ("MASK", "BLEND", "OPAQUE"):
                return "alpha_invalid"
            if "TEXCOORD_0" not in attrs and any(
                    k.endswith("Texture") for d in (mat, mat.get("pbrMetallicRoughness", {})) for k in d):
                return "missing_uv0"
            pos = meta["accessors"][attrs["POSITION"]]
            if pos["componentType"] != 5126 or "min" not in pos or "max" not in pos:
                return "position_format"
            radius = math.hypot(*(max(abs(a), abs(b)) for a, b in zip(pos["min"], pos["max"])))
            count = meta["accessors"][p.get("indices", attrs["POSITION"])]["count"] // 3
            if not count or not 0 < radius < math.inf:
                return "multi_primitive_empty"
            parts.append(dict(count=count, draws=draws, scale=2. ** min(0, 1-math.ceil(math.log2(radius)))))
    total = sum(p["count"] * p["draws"] for p in parts)
    if total <= budget:
        return "already_within_budget"
    minimum = sum(min(p["count"], 500) * p["draws"] for p in parts)
    if minimum > budget:
        return "multi_primitive_min_budget"
    # Clamp small parts first. Split the rest by triangle count, largest remainder first.
    left = budget
    for p in sorted(parts, key=lambda a: a["count"]):
        q, remainder = divmod(p["count"] * left, total)
        if q < 500:
            q = min(500, p["count"])
            left -= q*p["draws"]
            total -= p["count"]*p["draws"]
            remainder = 0
        p.update(target=q, fraction=remainder)
    spare = budget - sum(p["target"]*p["draws"] for p in parts)
    for p in sorted(parts, key=lambda a: -a["fraction"]):
        if p.pop("fraction") and spare >= p["draws"]:
            p["target"] += 1
            spare -= p["draws"]
        p["reduce"] = p["target"] < p["count"]
    return parts


def closed(x, f):
    # Count welded edges, not UV seams. A closed part must stay closed.
    _, ids = np.unique(x, axis=0, return_inverse=True)
    corners = ids.ravel()[f]
    a, b = corners.ravel(), np.roll(corners, 1, axis=1).ravel()
    keys = np.minimum(a, b) * np.int64(len(x)) + np.maximum(a, b)
    return bool((np.unique(keys, return_counts=True)[1] == 2).all())


def _scene(work, mode, source, output, parts):
    from studio_bridge import tools_ops as ops

    cmd = [shutil.which("node") or "node", str(ops.TOOLS_NODE/"game_multi.mjs"),
           mode, str(source.resolve()), str(output.resolve())]
    done = ops._run_tree(cmd, work, 600, os.environ.copy())
    if done.returncode:
        raise RuntimeError(f"multi {mode}: {done.stderr[-400:]}")
    data = json.loads((work/"scene.json").read_text())
    meshes = []
    for i, part in enumerate(parts):
        x = np.fromfile(work/f"{i}.xyz", "<f4").reshape(-1, 3)
        f = np.fromfile(work/f"{i}.idx", "<u4").reshape(-1, 3)
        if not len(f) or f.max() >= len(x) or len(f) != part.get("triangles", part["count"]):
            raise ValueError("unexpected part geometry")
        if mode == "split":
            part["closed"] = closed(x, f)
        elif part["closed"] and not closed(x, f):
            monitor.failure("multi_primitive_opened")
            raise RuntimeError("closed part opened")
        meshes.append((x, f))
    draws = []
    counts = [0]*len(parts)
    for d in data["draws"]:
        i = d["part"]
        counts[i] += 1
        x, f = meshes[i]
        m = np.reshape(d["matrix"], (4, 4)).T
        world = (x @ m[:3, :3].T + m[:3, 3]).astype("f")
        if not np.isfinite(world).all() or np.linalg.det(m[:3, :3]) == 0:
            raise ValueError("invalid instance transform")
        draws.append((world, f, parts[i]["reduce"]))
    if counts != [p["draws"] for p in parts]:
        raise ValueError("unexpected scene instances")
    return draws, data["shift"], data["stats"]


def shared(draws):
    # Compare referenced positions in scene space, including UV-split copies.
    points = [x[np.unique(f)] for x, f, _ in draws]
    xyz = np.concatenate(points)
    owner = np.repeat(np.arange(len(points)), [len(x) for x in points])
    order = np.lexsort(xyz.T)
    a, b = order[:-1], order[1:]
    return np.any((owner[a] != owner[b]) & (xyz[a] == xyz[b]).all(axis=1))


def _contact(a, b):
    # Separating axes for two triangles, including in-plane axes for coplanar faces.
    # All float32 coordinates are dyadic, so one common denominator suffices.
    scale = max(float(v).as_integer_ratio()[1] for t in (a, b) for v in t.flat)
    def integers(t):
        return [tuple(int(float(v)*scale) for v in x) for x in t]

    def cross(u, v):
        return (u[1]*v[2]-u[2]*v[1], u[2]*v[0]-u[0]*v[2], u[0]*v[1]-u[1]*v[0])

    def edges(t):
        return [tuple(x-y for x, y in zip(t[i], t[i-1])) for i in range(3)]

    a, b = integers(a), integers(b)
    e, f = edges(a), edges(b)
    n, m = cross(e[0], e[1]), cross(f[0], f[1])
    axes = itertools.chain((n, m), (cross(u, v) for u in e for v in f),
                           (cross(n, u) for u in e), (cross(m, v) for v in f))
    for x, y, z in axes:
        l, r = ([x*i+y*j+z*k for i, j, k in t] for t in (a, b))
        if max(l) < min(r) or max(r) < min(l):
            return False
    return True


def collides(draws):
    # Reject contacts between parts even when the intra-part checks passed.
    boxes = []
    for x, f, changed in draws:
        t = x[f]
        boxes.append((t, t.min(1), t.max(1), changed))

    def visit(a, b, i, j):
        if not len(i) or not len(j):
            return False
        if len(j) > len(i):
            return visit(b, a, j, i)
        lo, hi = a[1][i].min(0), a[2][i].max(0)
        j = j[((b[2][j] >= lo) & (b[1][j] <= hi)).all(axis=1)]
        if not len(j):
            return False
        if len(i) <= 8:
            for k in i:
                candidates = j[((b[2][j] >= a[1][k]) & (b[1][j] <= a[2][k])).all(axis=1)]
                if any(_contact(a[0][k], b[0][u]) for u in candidates):
                    return True
            return False
        axis = np.argmax(hi-lo)
        mid = len(i)//2
        order = np.argpartition(a[1][i, axis]+a[2][i, axis], mid)
        return visit(a, b, i[order[:mid]], j) or visit(a, b, i[order[mid:]], j)

    return any(visit(a, b, np.arange(len(a[0])), np.arange(len(b[0])))
               for a, b in itertools.combinations(boxes, 2) if a[3] or b[3])


def _part(work, i, part, size, params):
    from studio_bridge import tools_ops as ops

    source, result = work/f"{i}.glb", work/f"{i}-low.glb"
    if not part["reduce"]:
        part.update(triangles=part["count"], route="kept")
        return
    job = dict(targetTris=part["target"], textureSize=size, forBake=True, geometry=True)
    audit = os.environ.get("PW_GEOMETRY_AUDIT_DIR")
    try:
        if audit:
            dest = Path(audit)/str(i)
            dest.mkdir()
            os.environ["PW_GEOMETRY_AUDIT_DIR"] = str(dest)
        # A part taken out of its scene has no reliable occlusion context.
        # Keep every face, including the backs of nested and opaque parts.
        monitor.stage("visibility", visibilityPolicy="all_faces")
        cut = ops._game_mjs(source, result, job)
        if not cut.get("geometry") or not cut["budgetReached"]:
            raise RuntimeError("missed part budget")
        geo = cut["geometry"]
        monitor.stage("deviation")
        error = ops._Reference(ops._shaded(source)).compare(result, cut["shift"])[0]
        baked = ops._bake(source, result, cut["shift"], size, fill=bool(params.get("fill")),
                          far=max(error["maxPct"], error.get("lostMaxPct") or 0)/100, geometry=geo)
        part.update(triangles=ops._triangles_in_file(result), route=geo["route"],
                    geometry=geo, bakeSec=baked["seconds"])
        if audit:
            shutil.copyfile(result, dest/"model.glb")
    finally:
        if audit:
            os.environ["PW_GEOMETRY_AUDIT_DIR"] = audit


def run(source, output, params, parts):
    from studio_bridge import tools_ops as ops

    size = params.get("textureSize", 2048)
    budget = params.get("targetTris", 20000)
    monitor.stage("filter", primitiveCount=len(parts))
    with tempfile.TemporaryDirectory(prefix="parts-") as tmp:
        work = Path(tmp)
        (work/"plan.json").write_text(json.dumps(parts))
        draws, _, before = _scene(work, "split", source, output, parts)
        if shared(draws):
            return "multi_primitive_shared_seam"
        if collides(draws):
            return "multi_primitive_contact"
        del draws
        monitor.stage("setup", admission="passed")
        for i, part in enumerate(parts):
            _part(work, i, part, size, params)
        monitor.stage("assemble")
        draws, shift, after = _scene(work, "join", source, output, parts)
        if after["triangles"] > budget or shared(draws) or collides(draws):
            monitor.failure("multi_primitive_contact")
            raise RuntimeError("unsafe assembled geometry")
        del draws
    routes = sorted(set(p["route"] for p in parts) - {"kept"})
    route = "+".join(routes)
    monitor.stage("finalize", assembledRoute=route)
    after.update(targetTris=budget, budgetReached=True, bake=dict(used=True, size=size),
                 geometry=dict(route=route, targetTris=budget, parts=parts),
                 deviation=ops._Reference(ops._shaded(source)).compare(output, shift)[0])
    report = dict(operation="game_prep", before=before, after=after, shift=shift,
                  steps=[f"static geometry: {len(parts)} independent primitives, {route}"])
    ops._game_preview(source, output, params, report, True)
    return report
