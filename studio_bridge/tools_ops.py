"""Tools on a finished model — the work itself, shared by the RunPod tools worker and local runs.

Each tool takes a GLB on disk and writes a new GLB plus a report (checks before and after).
No network here: the caller downloads the input and uploads the result.

Compressed GLBs (Draco, meshopt, quantized — what Tripo, Meshy and our own showcase ship) are
unpacked first with gltf-transform (tools_node/decode.mjs): trimesh would read them as zeros.

  print_prep  weld, then make it one closed solid that keeps its surface (print_solid: patch the holes,
              fill a hollow skin, or a 0.5 mm wrap, whichever lost nothing and filled more); the voxel rebuild
              (print_remesh) is the fallback; optionally scale to a height in mm, stand the model
              on the plate (Y up, base at 0). Pieces hanging in mid-air are reported and removed unless
              params["floating"] is "keep"; the other choice is written too, as the "alternate" file.
              Walls thinner than the printer holds are thickened from inside; thin details seen from both
              sides grow on both, unless params["thinDetails"] is "keep". What is still thin is reported as
              spots ("thinSpots"). It is stood steady (print_solid.stand: bottom cut flat, laid down, or a
              base; "stand" in the report), unless params["stand"] is "keep"; params["base"] "none" adds no
              base. For FDM, a way up that PrusaSlicer finds faster and lighter is suggested ("printTurn": the
              file stays as it stands; no slicer, no suggestion), and the brim PrusaSlicer finds keeps it on the
              plate ("brim", print_slicer.brim_needed). params["printer"]
              is "fdm" (default) or "resin": every physical threshold comes from it (print_solid.Printer);
              for fdm params["nozzleMm"] 0.25 or 0.6 picks another nozzle (0.4 otherwise, print_solid.NOZZLES)
  game_prep   cut triangles to a budget and shrink textures, keeping materials and UVs
              (gltf-transform: tools_node/game.mjs), stand the model on the floor
  auto_rig    a skeleton and skin weights for any creature (SkinTokens, tools_rig/); the one tool that needs a
              GPU: it runs on the rig worker (Dockerfile.rig), the others on the CPU tools worker
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from studio_bridge import game_monitor as monitor
from studio_bridge.mesh_repair import load_glb_mesh, mesh_stats


TOOLS_NODE = Path(os.getenv("TOOLS_NODE_DIR", Path(__file__).resolve().parents[1] / "tools_node"))
TOOLS_BLENDER = Path(__file__).resolve().parents[1] / "tools_blender"
PACKED = {"KHR_draco_mesh_compression", "EXT_meshopt_compression", "KHR_mesh_quantization"}
DEFAULT_PRINT_HEIGHT_MM = 120.0
# Detail finer than this at print size can't be printed (an FDM layer is 0.1-0.2 mm, a resin pixel ~0.03 mm), but
# AI models carry plenty of it: direct3ds2_knight's 6.7M triangles fit in 1.66M within 0.01 mm. Every later step
# costs memory and time per triangle, so it goes first; only on models big enough for it to matter.
FINE_DETAIL_MM = 0.01
FINE_DETAIL_LOCK_MM = 0.02  # a spot the first pass moved farther than this is kept as it was
FINE_DETAIL_FROM_FACES = 500_000
# Up to this size the model as it came is kept beside the lighter one, for the repair to fall back on.
FULL_DETAIL_KEPT_UP_TO_FACES = 2_000_000
# The worker's memory: past this the guard stops a run before the container's limit kills the whole worker.
TOOLS_MEMORY_GB = float(os.getenv("TOOLS_MEMORY_GB") or 7.0)
# A run stopped for memory is tried once more with detail merged this coarsely: still under an FDM layer.
FINE_DETAIL_RETRY_MM = 0.05
GUARDED = {"print_prep", "game_prep"}
SOLID_STEPS = {
    "repair": "made one closed solid (holes patched)",
    "restored": "made one closed solid (holes patched, lost pieces given back)",
    "filled": "made one closed solid (hollow skin filled, its own surface kept)",
    "solidify": "made one closed solid (hollow skin filled)",
    "wrap": "made one closed solid (wrapped 0.5 mm)",
}


def _glb_json(path: Path) -> dict[str, Any]:
    with open(path, "rb") as fh:
        head = fh.read(20)
        if len(head) < 20 or head[:4] != b"glTF":
            raise ValueError("not a GLB file")
        return json.loads(fh.read(struct.unpack("<I", head[12:16])[0]))


def _has_colour(meta: dict[str, Any]) -> bool:
    """Colour of its own to bake: textures, or colours on the vertices (COLOR_0 multiplies the base colour in glTF;
    Unique3D, InstantMesh and TripoSR give no texture, only vertex colours)."""
    return bool(meta.get("textures")) or any(
        "COLOR_0" in p.get("attributes", {}) for m in meta.get("meshes", []) for p in m.get("primitives", []))


def _world_node(path: Path):
    """The transform of a root node named "world", which trimesh takes for its own base frame and drops
    (TRELLIS, TripoSR, Step1X and Hi3DGen name their root so); None when there is none or it does nothing."""
    import numpy as np
    import trimesh

    meta = _glb_json(path)
    nodes = meta.get("nodes") or []
    for node in nodes:
        if node.get("name") != "world":
            continue
        if "matrix" in node:
            m = np.asarray(node["matrix"], float).reshape(4, 4).T  # glTF stores columns
        else:
            m = trimesh.transformations.quaternion_matrix(np.roll(np.asarray(node.get("rotation", [0, 0, 0, 1]), float), 1))
            m[:3, :3] = m[:3, :3] * np.asarray(node.get("scale", [1, 1, 1]), float)
            m[:3, 3] = node.get("translation", [0, 0, 0])
        return None if np.allclose(m, np.eye(4)) else m
    return None


OVERLAP_MAX_TRIS = 3_000_000  # above this the cut and the measuring setup run one after the other


def _triangles_in_file(path: Path) -> int:
    """Triangles the file declares (index counts in its JSON), without reading the geometry."""
    meta = _glb_json(path)
    accessors = meta.get("accessors") or []
    total = 0
    for mesh in meta.get("meshes") or []:
        for prim in mesh.get("primitives") or []:
            if prim.get("mode", 4) != 4:
                continue
            idx = prim.get("indices")
            if idx is not None and idx < len(accessors):
                total += accessors[idx].get("count", 0) // 3
            elif "POSITION" in (prim.get("attributes") or {}):
                total += accessors[prim["attributes"]["POSITION"]].get("count", 0) // 3
    return total


def _glb_extensions(path: Path) -> set[str]:
    with open(path, "rb") as fh:
        head = fh.read(20)
        if len(head) < 20 or head[:4] != b"glTF":
            raise ValueError("not a GLB file")
        length = struct.unpack("<I", head[12:16])[0]
        meta = json.loads(fh.read(length))
    return set(meta.get("extensionsUsed") or [])


def _unpacked(path: Path) -> Path:
    """The same model with plain geometry; the file itself when it already is."""
    if not (_glb_extensions(path) & PACKED):
        return path
    node = shutil.which("node")
    if not node or not (TOOLS_NODE / "decode.mjs").is_file():
        raise RuntimeError("compressed model, and no gltf-transform here to unpack it")
    fd, name = tempfile.mkstemp(suffix=".glb")
    os.close(fd)
    out = Path(name)
    done = subprocess.run(
        [node, str(TOOLS_NODE / "decode.mjs"), str(path), str(out)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if done.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"could not unpack the model: {done.stderr.strip()[-300:]}")
    return out


def _merge_fine_detail(mesh, mm_per_unit: float, limit_mm: float = FINE_DETAIL_MM, always: bool = False):
    """Collapse triangles while the surface stays within FINE_DETAIL_MM at print size (tools_node/simplify.mjs,
    meshoptimizer; open borders locked). meshoptimizer's own error reads low at tips and sharp edges (a first
    pass moved 94 of direct3ds2_knight's 3.4M vertices over 0.1 mm, one 0.45 mm), so the distance is measured
    here, and spots that moved more than FINE_DETAIL_LOCK_MM are locked, with the vertices round them, for a
    second pass. Returns the lighter mesh and what was done; the mesh itself and None when the model is small
    or nothing could go."""
    import igl
    import numpy as np
    import trimesh

    faces_before = len(mesh.faces)
    node = shutil.which("node")
    if (faces_before < FINE_DETAIL_FROM_FACES and not always) or not node or not (TOOLS_NODE / "simplify.mjs").is_file():
        return mesh, None
    lock_mm = FINE_DETAIL_LOCK_MM * limit_mm / FINE_DETAIL_MM
    V0, F0 = np.asarray(mesh.vertices, np.float64), np.asarray(mesh.faces, np.int64)
    tmp = Path(tempfile.mkdtemp())
    try:
        V0.astype(np.float32).tofile(tmp / "v.f32")
        F0.astype(np.uint32).tofile(tmp / "f.u32")
        locked = None
        for _ in range(2):
            args = [node, str(TOOLS_NODE / "simplify.mjs"), str(tmp / "v.f32"), str(tmp / "f.u32"),
                    repr(float(limit_mm / mm_per_unit)), str(tmp / "out.u32")]
            if locked is not None:
                locked.astype(np.uint8).tofile(tmp / "lock.u8")
                args.append(str(tmp / "lock.u8"))
            done = subprocess.run(args, capture_output=True, text=True, timeout=600)
            if done.returncode != 0:
                print(f"fine detail kept: {done.stderr.strip()[-300:]}")
                return mesh, None
            faces = np.fromfile(tmp / "out.u32", dtype=np.uint32).astype(np.int64).reshape(-1, 3)
            if len(faces) == 0 or len(faces) >= faces_before:
                return mesh, None
            # Every original vertex against the new surface, in mm (vertices are reused, so unused ones are fine).
            moved = np.sqrt(igl.point_mesh_squared_distance(V0, V0, faces)[0]) * mm_per_unit
            far = moved > lock_mm
            if not far.any():
                break
            ring = np.zeros(len(V0), dtype=bool)
            ring[F0[far[F0].any(axis=1)].ravel()] = True  # the far vertices and the ones round them
            locked = ring if locked is None else locked | ring
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    light = trimesh.Trimesh(V0, faces, process=False)
    light.remove_unreferenced_vertices()
    # And back: fixed points on the new surface (the same every run) to the original.
    pts, _ = trimesh.sample.sample_surface(light, 200_000, seed=0)
    back = np.sqrt(igl.point_mesh_squared_distance(pts, V0, F0)[0]) * mm_per_unit
    return light, {
        "faces": [faces_before, int(len(light.faces))],
        "maxMm": round(float(max(moved.max(), back.max())), 4),
        "p999Mm": round(float(np.percentile(moved, 99.9)), 4),
        "lockedVertices": int(locked.sum()) if locked is not None else 0,
        "limitMm": limit_mm,
    }


def _load(path: Path, shape_only: bool = False):
    """Load for mesh work, refusing a model that came out empty or flat rather than 'fixing' it."""
    plain = _unpacked(path)
    try:
        mesh = load_glb_mesh(plain, shape_only)
    finally:
        if plain != path:
            try:
                plain.unlink(missing_ok=True)
            except OSError:  # Windows keeps it open while trimesh holds the scene; Linux workers don't
                pass
    if len(mesh.faces) == 0 or float(max(mesh.extents)) <= 0:
        raise ValueError("could not read the model's geometry")
    return mesh


def _components(mesh) -> int:
    """Separate pieces, counted on the face graph (mesh.split builds a mesh per piece: minutes on 1M faces)."""
    import numpy as np
    import trimesh

    if len(mesh.faces) == 0:
        return 0
    labels = trimesh.graph.connected_component_labels(mesh.face_adjacency, node_count=len(mesh.faces))
    return int(len(np.unique(labels)))


def _print_checks(mesh) -> dict[str, Any]:
    """What a print person wants to know: closed, one piece, how big, how much plastic."""
    stats = mesh_stats(mesh)
    extents = [float(v) for v in mesh.extents]  # metres: glTF units
    stats["components"] = _components(mesh)
    stats["sizeMm"] = [round(v * 1000, 1) for v in extents]
    stats["heightMm"] = round(extents[1] * 1000, 1)
    stats["volumeCm3"] = round(float(mesh.volume) * 1e6, 2) if mesh.is_watertight else None
    return stats


def _close_holes_pymeshlab(mesh, max_hole_size: int):
    """Close holes with pymeshlab when the image has it; trimesh's fill_holes only fixes small ones."""
    try:
        import pymeshlab  # noqa: F401
    except ImportError:
        return mesh, False
    from studio_bridge.mesh_repair import repair_pymeshlab

    tmp_dir = Path(tempfile.mkdtemp(prefix="tools-"))
    src, dst = tmp_dir / "in.ply", tmp_dir / "out.ply"
    mesh.export(src)
    repair_pymeshlab(src, dst, max_hole_size=max_hole_size)
    import trimesh

    closed = trimesh.load(dst, force="mesh", process=False)
    return closed, True


def print_prep(in_path: Path, out_path: Path, params: dict[str, Any]) -> dict[str, Any]:
    import time

    import numpy as np
    import trimesh

    t0 = time.time()
    timings: dict[str, float] = {}
    mesh = _load(in_path)
    steps: list[str] = []

    # Merge by position only: seams split by UVs and normals would otherwise stay open edges.
    # Welding doesn't change the shape, so "before" is measured after it — on raw GLB triangle
    # soup every face would count as its own piece with three open edges.
    mesh.merge_vertices(merge_tex=True, merge_norm=True)
    mesh.update_faces(mesh.nondegenerate_faces())
    mesh.update_faces(mesh.unique_faces())
    mesh.remove_unreferenced_vertices()
    from studio_bridge.print_solid import zip_rims

    mesh = zip_rims(mesh)  # open rims lying on each other, a hair apart, sewn shut too
    before = _print_checks(mesh)
    steps.append("welded")
    timings["load"] = round(time.time() - t0, 1)
    t = time.time()

    height_mm = params.get("heightMm")
    from studio_bridge.print_solid import printer_for

    printer = printer_for(params.get("printer"), params.get("nozzleMm"))
    remesh = solid = fine = thin = None
    # The solid is made at a print scale: the tolerances (a 3 mm ball, 0.5 mm wrap, 1 mm loss) are physical.
    # Without a height the model is taken as a typical figurine; very small or large prints are worked at
    # the nearest sane size, so the tolerances scale with them.
    current = float(mesh.extents[1])
    work_mm = min(max(float(height_mm or DEFAULT_PRINT_HEIGHT_MM), 40.0), 250.0)
    mm_per_unit = work_mm / current if current > 0 else 1000.0
    try:
        from studio_bridge.print_solid import _lean, make_solid

        # A run the memory guard stopped comes back with coarser detail (see run_operation).
        retry_mm = params.get("fineDetailMm")
        full = mesh if len(mesh.faces) <= FULL_DETAIL_KEPT_UP_TO_FACES and not retry_mm else None
        mesh, fine = _merge_fine_detail(mesh, mm_per_unit, float(retry_mm or FINE_DETAIL_MM), always=bool(retry_mm))
        if fine:
            timings["fineDetail"] = round(time.time() - t, 1)
            steps.append(f"detail finer than {fine['limitMm']:g} mm merged: {fine['faces'][0]:,} → {fine['faces'][1]:,} triangles")

        # The checks above left trimesh's edge tables on the mesh, alive through the whole solid step.
        mesh, solid = make_solid(_lean(mesh), mm_per_unit, full=_lean(full) if fine and full is not None else None, printer=printer,
                                 thicken_seen=str(params.get("thinDetails") or "thicken") != "keep")
        full = None
        if solid.get("repairedFromFull"):
            steps.append("the repair needed the full detail: done on the model as it came")
        solid["atHeightMm"] = work_mm
        steps.append(SOLID_STEPS.get(solid["method"], "made one closed solid"))
        th = solid.get("thickened")
        if th:
            text = f"thin walls thickened to {th['toMm']:g} mm from inside ({th['addedCm3']:g} cm³ added)"
            if th["bothSeen"]:
                text += "; thin details seen from both sides grew a little on both"
            steps.append(text)
        if solid.get("thinWalls"):
            steps.append(f"walls stay thin (about {solid['resultWallMm']:g} mm): it may print as a fragile shell")
    except Exception as exc:  # the old path: close holes, and rebuild from voxels when that falls short
        print(f"print_solid failed, voxel fallback: {exc}")
        if not mesh.is_watertight:
            original = mesh.copy()
            mesh, used = _close_holes_pymeshlab(mesh, int(params.get("maxHoleSize") or 5000))
            if used:
                steps.append("holes closed (pymeshlab)")
            trimesh.repair.fill_holes(mesh)
            if not mesh.is_watertight:
                from studio_bridge.print_remesh import remesh_solid

                mesh, remesh = remesh_solid(mesh, mm_per_unit, compare_to=original)
                steps.append(f"rebuilt as a closed solid ({remesh['voxelMm']:g} mm detail)")
    trimesh.repair.fix_normals(mesh)
    steps.append("normals fixed")
    timings["solid"] = round(time.time() - t, 1)
    t = time.time()

    # Pieces hanging in mid-air: the user chooses, the default is to remove them. Both files are made, so
    # the choice is instant; the main one follows params["floating"], the other goes out as "alternate".
    # Only pieces farther from the model than their own length are left by now: the bridge step pins the rest,
    # chained (a cage's rods hang by other rods), so a fallen-apart cage comes here whole.
    from studio_bridge.print_solid import split_floating

    try:
        body, pieces, about = split_floating(mesh, mm_per_unit, printer)
    except Exception as exc:  # a report extra: never worth failing the print for
        print(f"floating pieces not checked: {exc}")
        body, pieces, about = mesh, None, []
    keep = str(params.get("floating") or "remove") == "keep"
    timings["floating"] = round(time.time() - t, 1)
    t = time.time()

    # Scale and plate placement come from the body alone, so both files line up and the body sits on Y=0.
    s = 1.0
    if height_mm and float(body.extents[1]) > 0:
        s = float(height_mm) / 1000.0 / float(body.extents[1])
        steps.append(f"scaled to {float(height_mm):g} mm")
    lo, hi = body.bounds * s
    shift = np.array([-(lo[0] + hi[0]) / 2, -lo[1], -(lo[2] + hi[2]) / 2])
    for m in (body, pieces):
        if m is not None:
            m.apply_scale(s)
            m.apply_translation(shift)
    steps.append("placed on plate")
    to_mm = 1000.0 if height_mm else mm_per_unit  # the file is in metres when a height was asked for

    # Standing steady on the plate and later on a shelf: upright as made, its bottom cut flat if need be; an
    # object the generator stood on its tip is laid down, a figure that can't stand gets a base.
    stood = None
    moved = None  # the move the pieces followed, for their report positions
    if str(params.get("stand") or "auto") != "keep":
        from studio_bridge.print_solid import STEADY_TIP_DEG, stand

        try:
            new, T, stood = stand(trimesh.Trimesh(np.asarray(body.vertices) * to_mm, body.faces, process=False),
                                  printer, base=str(params.get("base") or "auto"))
            if new is not None:
                body = trimesh.Trimesh(np.asarray(new.vertices) / to_mm, new.faces, process=False)
                if pieces is not None:
                    T = T.copy()
                    T[:3, 3] /= to_mm
                    pieces.apply_transform(T)
                    moved = T
            if stood["pose"] == "lying":
                steps.append("laid down: it can't stand upright")
            if stood.get("cutMm"):
                steps.append(f"bottom cut flat by {stood['cutMm']:g} mm to stand on the plate ({stood['cutCm3']:g} cm³)")
            if stood.get("base"):
                b = stood["base"]
                steps.append(f"added a base {b['diameterMm']:g} mm across and {b['heightMm']:g} mm high: it couldn't stand alone")
            tip = stood["tipDeg"]
            steps.append(f"stands steady: tips over only past {tip:.0f}°" if tip >= STEADY_TIP_DEG else
                         f"wobbly: a knock past {max(tip, 0):.0f}° tips it over; a base would steady it")
        except Exception as exc:  # a report extra: never worth failing the print for
            print(f"standing not checked: {exc}")
    timings["stand"] = round(time.time() - t, 1)
    t = time.time()

    # Whether it fits the printer at the size asked for, turned about the vertical if only so; checked only when a
    # size was asked for (otherwise the file keeps its own units and the size it prints at isn't known).
    plate = None
    if height_mm:
        from studio_bridge.print_solid import plate_fit

        try:
            plate = plate_fit(trimesh.Trimesh(np.asarray(body.vertices) * to_mm, body.faces, process=False), printer)
            W, D, H = (f"{v:g}" for v in plate["plateMm"])
            if plate["fits"] and plate["turnDeg"]:
                a = np.radians(plate["turnDeg"])
                T = np.array([[np.cos(a), 0, np.sin(a), 0], [0, 1, 0, 0], [-np.sin(a), 0, np.cos(a), 0], [0, 0, 0, 1]])
                turned = trimesh.transform_points(np.asarray(body.vertices), T)
                lo, hi = turned.min(0), turned.max(0)
                T[0, 3], T[2, 3] = -(lo[0] + hi[0]) / 2, -(lo[2] + hi[2]) / 2
                body.apply_transform(T)
                if pieces is not None:
                    pieces.apply_transform(T)
                    moved = T if moved is None else T @ moved
                steps.append(f"turned {plate['turnDeg']:g}° on the plate to fit the printer ({W} × {D} mm)")
            elif not plate["fits"]:
                plate["maxHeightMm"] = int(float(height_mm) * plate["scale"])
                steps.append(f"too big for the printer ({W} × {D} × {H} mm): choose a height of {plate['maxHeightMm']} mm or less")
        except Exception as exc:  # a report extra: never worth failing the print for
            print(f"plate not checked: {exc}")
    too_big = plate is not None and not plate["fits"]  # the slicer refuses it: no turn or brim advice to look for
    timings["plate"] = round(time.time() - t, 1)
    t = time.time()

    # Walls thinner than the printer holds, measured at the size it prints at (in its own units at the working
    # scale when no height was asked for). Positions as the floating pieces'.
    from studio_bridge.print_solid import thin_spots

    try:
        thin = thin_spots(trimesh.Trimesh(np.asarray(body.vertices) * to_mm, body.faces, process=False), printer)
        for spot in thin["spots"]:
            spot["centerMm"] = [round(v / to_mm * 1000.0, 1) for v in spot["centerMm"]]
            spot["sizeMm"] = [round(v / to_mm * 1000.0, 1) for v in spot["sizeMm"]]
        if thin["spots"]:  # how much, not just whether: a 0.05 % fin edge and a 50 % paper skin read differently
            pct = lambda x: f"{x * 100:.2g} %"  # noqa: E731
            text = f"thin walls: {pct(thin['share'])} of the surface is under {printer.min_wall_mm:g} mm and may break"
            if thin["unprintableShare"] > 0:
                text += f"; {pct(thin['unprintableShare'])} is under {printer.min_print_mm:g} mm and won't print"
            steps.append(text)
    except Exception as exc:  # a report extra: never worth failing the print for
        print(f"wall thickness not checked: {exc}")
    timings["thickness"] = round(time.time() - t, 1)
    t = time.time()

    # Which way up it prints with least support: a suggestion beside the file, which stays as it stands.
    turn = None
    if printer.name == "fdm" and not too_big:
        from studio_bridge.print_solid import print_turn

        try:
            turn = print_turn(trimesh.Trimesh(np.asarray(body.vertices) * to_mm, body.faces, process=False), printer)
            if "turned" in turn:
                steps.append(f"prints {turn['turned']['savedMinutes']:.0f} min faster with {turn['turned']['savedGrams']:g} g less plastic "
                             f"turned another way up (PrusaSlicer: {printer.slicer_name})")
        except Exception as exc:  # a report extra: never worth failing the print for
            print(f"print turn not checked: {exc}")
    timings["printTurn"] = round(time.time() - t, 1)
    t = time.time()

    # How wide a brim keeps it on the plate while it prints, as it stands and turned the suggested way.
    brim = None
    if printer.name == "fdm" and not too_big:
        from studio_bridge.print_slicer import brim_needed

        try:
            mesh_mm = trimesh.Trimesh(np.asarray(body.vertices) * to_mm, body.faces, process=False)
            brim = brim_needed(mesh_mm, ini=printer.slicer_ini)
            if brim is not None and brim["brimMm"] > 0:
                steps.append(f"may come loose from the plate while printing: turn on a {brim['brimMm']} mm brim in the slicer"
                             + ("" if brim["holds"] else " (PrusaSlicer still finds it loose even so)"))
            if brim is not None and turn is not None and "turned" in turn:
                turned_brim = brim_needed(mesh_mm, turn["turned"]["rotation"], ini=printer.slicer_ini)
                if turned_brim is not None:
                    turn["turned"]["brim"] = turned_brim
        except Exception as exc:  # a report extra: never worth failing the print for
            print(f"brim not checked: {exc}")
    timings["brim"] = round(time.time() - t, 1)
    t = time.time()

    floating = None
    if pieces is not None:
        unit_mm = 1000.0  # glTF is metres
        floating = {
            "count": len(about),
            "volumeCm3": round(sum(p["volumeCm3"] for p in about), 3),
            "pieces": [
                {
                    "volumeCm3": p["volumeCm3"],
                    "gapMm": p["gapMm"],
                    "centerMm": [round(float(v), 1) for v in _moved(p["_center"] * s + shift, moved) * unit_mm],
                    "sizeMm": [round(float(v), 1) for v in p["_size"] * s * unit_mm],
                }
                for p in about
            ],
            "default": "remove",
            "file": "keep" if keep else "remove",
            "alternate": "remove" if keep else "keep",
        }
        n = floating["count"]
        what = f"{n} floating piece{'s' if n != 1 else ''} ({floating['volumeCm3']:g} cm³)"
        steps.append(f"kept {what}" if keep else f"removed {what}")

    with_pieces = {"body": body, "floating": pieces} if pieces is not None else {"body": body}
    main = with_pieces if keep else {"body": body}
    _export_print(main, out_path)
    report = {"operation": "print_prep", "steps": steps, "before": before, "after": _print_checks(_joined(main))}
    if floating:
        alt = out_path.with_name(out_path.stem + "-alternate.glb")
        _export_print({"body": body} if keep else with_pieces, alt)
        report["floating"] = floating
        report["extraFiles"] = {"alternate": str(alt)}
    if solid:
        report["solid"] = solid
    if thin is not None:
        report["thinSpots"] = thin
    if stood is not None:
        report["stand"] = stood
    if plate is not None:
        report["plate"] = plate
    if turn is not None:
        report["printTurn"] = turn
    if brim is not None:
        report["brim"] = brim
    report["printer"] = printer.name
    if printer.nozzle_mm:
        report["nozzleMm"] = printer.nozzle_mm
    if remesh:
        report["remesh"] = remesh
    timings["export"] = round(time.time() - t, 1)
    if fine:
        report["fineDetail"] = fine
    report["timings"] = timings
    return report


def _moved(point, T):
    import trimesh

    return point if T is None else trimesh.transform_points(point[None], T)[0]


def _joined(parts: dict[str, Any]):
    import trimesh

    meshes = [m for m in parts.values() if m is not None]
    return meshes[0] if len(meshes) == 1 else trimesh.util.concatenate(meshes)


FOLD_DEG = 60.0  # three.js's own crease angle (BufferGeometryUtils.toCreasedNormals: PI / 3)


def _fold_free_normals(m):
    """One normal per vertex, faces folded against the rest left out: the area-weighted mean of the faces round the
    vertex (trimesh's, as before), then the area-weighted mean of only those within FOLD_DEG of it. The union and
    simplify of thickening leave folds of a few faces (< 0.05 mm, nothing a printer makes); averaged in, they shade a
    dark dent that isn't in the shape (trellis2_crown: a notch on a stone, gone with flat faces). Splitting the
    vertices there (three.js's creased normals) shaded the same spots right but drew seams along each split; one
    normal a vertex keeps the solid's own vertices and faces."""
    import numpy as np

    V, F = np.asarray(m.vertices, np.float64), np.asarray(m.faces, np.int64)
    cr = np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]])  # twice the area, along the normal
    fn = cr / np.maximum(np.linalg.norm(cr, axis=1, keepdims=True), 1e-300)
    n0 = np.zeros_like(V)
    for k in range(3):
        np.add.at(n0, F[:, k], cr)
    n0 /= np.maximum(np.linalg.norm(n0, axis=1, keepdims=True), 1e-300)
    n1 = np.zeros_like(V)
    for k in range(3):
        ok = (fn * n0[F[:, k]]).sum(1) > np.cos(np.radians(FOLD_DEG))
        np.add.at(n1, F[ok, k], cr[ok])
    none = np.linalg.norm(n1, axis=1) == 0
    n1[none] = n0[none]
    return n1 / np.maximum(np.linalg.norm(n1, axis=1, keepdims=True), 1e-300)


def _export_print(parts: dict[str, Any], path: Path) -> None:
    """One node per part ("body", "floating"), so the studio can tint the pieces the user may remove.
    One plain material: a print has no texture, and a clay look shows the shape best.
    Normals by _fold_free_normals: plain smooth ones shade the thickening's tiny folds as dents."""
    import numpy as np
    import trimesh

    scene = trimesh.Scene()
    for name, m in parts.items():
        if m is None:
            continue
        m = trimesh.Trimesh(m.vertices, m.faces, vertex_normals=_fold_free_normals(m), process=False)
        m.visual = trimesh.visual.TextureVisuals(
            material=trimesh.visual.material.PBRMaterial(
                baseColorFactor=np.array([200, 196, 188, 255], dtype=np.uint8),
                metallicFactor=0.0,
                roughnessFactor=0.9,
            )
        )
        scene.add_geometry(m, geom_name=name, node_name=name)
    scene.export(path, file_type="glb", include_normals=True)  # without normals three.js renders it black


def _as_drawn(geom):
    """Vertices, faces and normals of a trimesh geometry as a viewer draws them, plus which file vertex
    each drawn vertex is (to carry UVs over). A file without normals is drawn flat, as glTF says; trimesh
    would make up smooth ones that change with how the vertices happen to be welded."""
    import numpy as np

    if "vertex_normals" in geom._cache.cache:  # the file's own
        return np.asarray(geom.vertices), np.asarray(geom.faces), np.asarray(geom.vertex_normals), np.arange(len(geom.vertices))
    corner = np.asarray(geom.faces).reshape(-1)
    flat = np.repeat(np.asarray(geom.face_normals), 3, axis=0)
    return np.asarray(geom.vertices)[corner], np.arange(len(corner)).reshape(-1, 3), flat, corner


def _in_world(gv, gf, gn, matrix):
    """A mesh where its node puts it, as an engine draws it (glTF 2.0): points by the matrix, normals by its
    inverse transpose (right under a stretch along one axis too), and when the matrix mirrors (determinant
    below 0) each triangle's corners in reverse order, so its front still faces out. Mirrored but not turned,
    the whole model faced inwards and the hidden-face finder left every triangle out (the zoo's negscale)."""
    import numpy as np
    import trimesh

    m3 = matrix[:3, :3]
    det = float(np.linalg.det(m3))
    turned = gn @ (np.linalg.inv(m3).T if abs(det) > 1e-30 else m3).T
    faces = gf[:, ::-1] if det < 0 else gf
    return trimesh.transform_points(gv, matrix), faces, turned / np.linalg.norm(turned, axis=1, keepdims=True).clip(1e-12)


def _shaded(path: Path):
    """Vertices, faces and the file's own vertex normals (what the light uses), in model space,
    and, when a node moves a mesh, every vertex where its mesh holds it (else None).

    `_load` merges into one trimesh and recomputes normals; a scene keeps the ones the file has.
    """
    import numpy as np
    import trimesh

    plain = _unpacked(path)
    try:
        scene = trimesh.load(plain, process=False)
    finally:
        if plain != path:
            try:
                plain.unlink(missing_ok=True)
            except OSError:  # Windows keeps it open while trimesh holds the scene
                pass
    if isinstance(scene, trimesh.Trimesh):
        scene = trimesh.Scene(scene)
    world = _world_node(path)
    verts, faces, normals, own, offset, moved = [], [], [], [], 0, False
    for node in scene.graph.nodes_geometry:
        matrix, name = scene.graph[node]
        if world is not None:
            matrix = world @ matrix
        geom = scene.geometry.get(name)
        if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
            continue
        moved = moved or not np.allclose(matrix, np.eye(4))
        gv, gf, gn, _ = _as_drawn(geom)
        wv, wf, wn = _in_world(gv, gf, gn, matrix)
        normals.append(wn)
        verts.append(wv)
        own.append(gv)
        faces.append(wf + offset)
        offset += len(gv)
    if not faces:
        raise ValueError("could not read the model's geometry")
    # The fourth: each vertex where its mesh holds it, when a node moves it (None when none does): game.mjs
    # keeps vertices found by the mesh's own positions.
    return np.vstack(verts), np.vstack(faces), np.vstack(normals), np.vstack(own) if moved else None


def _spread(area, count: int, phase: float = 0.5):
    """`count` points spread evenly over triangles of these areas: the k-th stands for the k-th equal share of
    the total area (at `phase` of it), placed inside its triangle by a fixed pattern (the R2 sequence). Random
    points (a fixed seed, but random) made a measure jumpy: a cut a hair different, or the same cut with its
    faces in another order, met other points, and a round of the cut flipped between kept and dropped (the
    dragon 18.5 <-> 19.5%). Even ones move little when the surface moves little. Returns the triangle each
    point is on and its barycentric weights, shaped to multiply the corners."""
    import numpy as np

    total = np.cumsum(area)
    pick = np.searchsorted(total, (np.arange(count) + phase) / count * total[-1], side="right").clip(0, len(area) - 1)
    g = 1.32471795724474602596  # the plastic number: R2's two steps are 1/g and 1/g**2
    u = (phase + np.arange(count) / g) % 1.0
    v = (phase + np.arange(count) / g**2) % 1.0
    over = u + v > 1
    u[over], v[over] = 1 - u[over], 1 - v[over]
    return pick, np.stack([1 - u - v, u, v], axis=1)[:, :, None]


def _reach_all(*points):
    """meshlab's Hausdorff keeps only the samples it finds a closest point for within `maxdist` (by default half
    the box diagonal) and drops the rest without a word: a cut that lost a whole part came back with fewer
    samples than vertices and the job failed (the zoo's tjunction). No two points of these meshes lie further
    apart than the diagonal of the box around all of them, so with that as the limit every sample comes back."""
    import numpy as np
    import pymeshlab

    every = np.vstack([np.asarray(p, float).reshape(-1, 3) for p in points])
    return pymeshlab.PureValue(float(np.linalg.norm(every.max(0) - every.min(0))) * 1.001 + 1e-9)


class _Reference:
    """The original, ready to measure lighter versions against, built once per job.

    Everything that only depends on the original — a mesh ready for meshlab, the face corners and normals,
    the search trees over face centres and over points spread on its surface — is made here, so
    a second cut is measured without rebuilding any of it. Results are moved back by the shift
    `game.mjs` applied, rather than moving the original, so nothing here depends on the cut.
    """

    SPREAD_MIN, SPREAD_MAX = 200_000, 1_000_000

    def __init__(self, original):
        import numpy as np
        import pymeshlab
        from scipy.spatial import cKDTree

        self.ov, self.of, self.on, self.moved = original
        # The shape is measured at points, the shading by each face's own corner normals: weld corners at the same
        # spot into one point (exact, nothing rounded), keep the normals by face corner, and give each of the
        # file's vertices its point's result back (`unweld`). A flat-shaded file has three corners per point (its
        # normals differ face to face): sphere_5M, 5.2M triangles, 15.7M vertices for 2.6M points, kept them all
        # here and in meshlab, 11.7 GB (2026-12-04). A smooth mesh welds only its UV seams.
        self.face_normals = self.on[self.of]
        del self.on
        positions = np.ascontiguousarray(self.ov)
        _, first, self.unweld = np.unique(positions.view(np.dtype((np.void, positions.itemsize * 3))).ravel(),
                                          return_index=True, return_inverse=True)
        keep = np.sort(first)  # in the file's order, so a model with nothing to weld is measured as before
        self.unweld = np.searchsorted(keep, first)[self.unweld.ravel()]
        self.ov, self.of = self.ov[keep], self.unweld[self.of]
        self.size = float((self.ov.max(0) - self.ov.min(0)).max()) or 1.0
        self.mesh = pymeshlab.Mesh(self.ov, self.of)
        self.tri = self.ov[self.of]
        self.cross = np.cross(self.tri[:, 1] - self.tri[:, 0], self.tri[:, 2] - self.tri[:, 0])
        area = np.linalg.norm(self.cross, axis=1)
        rng = np.random.default_rng(1)
        spread = int(min(self.SPREAD_MAX, max(self.SPREAD_MIN, 2 * len(self.of))))
        self.spread_face = rng.choice(len(self.of), spread, p=area / area.sum())
        a, b = rng.random(spread), rng.random(spread)
        over = a + b > 1
        a[over], b[over] = 1 - a[over], 1 - b[over]
        spread_points = (self.tri[self.spread_face] * np.stack([1 - a - b, a, b], axis=1)[:, :, None]).sum(1)
        self.by_centre = cKDTree(self.tri.mean(1))
        self.by_spread = cKDTree(spread_points)
        self.by_vertex = cKDTree(self.ov)
        # Each vertex stands for a third of the area of the faces around it: the mean over
        # vertices then counts surface, not how densely the generator happened to mesh a spot.
        self.vertex_area = np.zeros(len(self.ov))
        for corner in range(3):
            np.add.at(self.vertex_area, self.of[:, corner], area / 6)

    def compare(self, out_path: Path, shift: list[float], find_lost: bool = False):
        """How much the lighter model differs from the original, in shape and in shading.

        Shape, as % of the model's largest side, both ways and the same every time for the same
        model (no random samples, so a decision on it can't flip between runs):
        - old → new (did a part go missing): every vertex of the original against the new surface;
          the mean weighs each vertex by the surface it stands for.
        - new → old (did it bulge or sink): the new model's vertices and fixed points spread over
          its faces against the original surface.
        Shading: the angle between the normals the light uses on the new surface and on the old
        one nearby. Shape alone missed it when a cut model looked chrome; this catches that.
        With `find_lost`, also returns how far each original vertex is from the new surface (% of
        size): where that is large, a part went missing. Otherwise the second value is None.
        """
        import numpy as np
        import pymeshlab
        import trimesh

        rv, rf, rn, _ = _shaded(out_path)
        rv = rv - np.asarray(shift)
        # The points spread over the new faces are picked by face number and corner: put faces and corners
        # in an order of their own (by where they are), so the same surface measures the same whatever order
        # game.mjs drew it in. Put in GPU order, the Pixal3D knight came out 3.68 -> 3.95% off. Corners at
        # one spot (split by a UV seam) rank the same.
        rank = np.unique(rv[rf.reshape(-1)], axis=0, return_inverse=True)[1].reshape(-1, 3)
        turn = (np.arange(3)[None] + rank.argmin(1)[:, None]) % 3  # the lowest corner first, winding kept
        rf = np.take_along_axis(rf, turn, 1)
        rank = np.take_along_axis(rank, turn, 1)
        rf = rf[np.lexsort(rank.T[::-1])]
        # A fresh set each time (meshlab crashes when meshes are taken out of one), with the
        # original's ready-made copy.
        ms = pymeshlab.MeshSet()
        ms.add_mesh(self.mesh)
        ms.add_mesh(pymeshlab.Mesh(rv, rf))

        # Old → new: every original vertex. Meshlab gives them back in vertex order.
        ms.get_hausdorff_distance(
            sampledmesh=0, targetmesh=1, samplevert=True, sampleface=False, samplenum=len(self.ov), savesample=True,
            maxdist=_reach_all(self.ov, rv),
        )
        saved = {ms.mesh(i).label(): ms.mesh(i).vertex_matrix() for i in range(2, ms.mesh_number())}
        sampled, nearest = saved["Hausdorff Sample Point"], saved["Hausdorff Closest Points"]
        if sampled.shape != self.ov.shape or not np.allclose(sampled, self.ov, atol=1e-6 * self.size):
            raise RuntimeError("meshlab changed the order of the original's vertices")
        to_new = np.linalg.norm(sampled - nearest, axis=1)

        # New → old: the new vertices plus points spread evenly over its faces.
        tri = rv[rf]
        cross = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        area = np.linalg.norm(cross, axis=1)
        pick, bary = _spread(area, 200_000)
        cloud = np.vstack([rv, (tri[pick] * bary).sum(1)])
        ms.add_mesh(pymeshlab.Mesh(cloud))
        cloud_at = ms.mesh_number() - 1
        to_old = ms.get_hausdorff_distance(
            sampledmesh=cloud_at, targetmesh=0, samplevert=True, sampleface=False, samplenum=len(cloud), savesample=find_lost,
            maxdist=_reach_all(self.ov, cloud),
        )

        mean_to_new = float((to_new * self.vertex_area).sum() / self.vertex_area.sum())
        shape = {
            "meanPct": round(max(mean_to_new, to_old["mean"]) / self.size * 100, 3),
            "maxPct": round(max(float(to_new.max()), to_old["max"]) / self.size * 100, 2),
            # The worst original vertex off the new surface: exact, every vertex, no points picked. The max
            # above is partly the farthest of 200k points, and moves about 1% with where they fall (the dragon
            # 3.69-3.81); decisions go by this one.
            "missingMaxPct": round(float(to_new.max()) / self.size * 100, 3),
        }
        lost = None
        if find_lost:
            lost = to_new / self.size * 100
            # The other way too: where the new surface stands off the original, the bake's rays (they look
            # bake.py's REACH, 0.5% of the size, either side) miss it or catch a part beside it. The dragon at
            # 10k: a black dot (1.3x the reach off) and a red patch off its mouth (1.05x) at sharp corners
            # (2026-11-09). Each such point counts for the original vertex nearest the spot it should lie on.
            # Meshlab names a second save "Hausdorff Sample Point(1)" and so on.
            saved = {ms.mesh(i).label().split("(")[0]: ms.mesh(i).vertex_matrix() for i in range(cloud_at + 1, ms.mesh_number())}
            off, on = saved["Hausdorff Sample Point"], saved["Hausdorff Closest Points"]
            stands_off = np.linalg.norm(off - on, axis=1) / self.size * 100
            far = stands_off > KEEP_LOST_PCT
            if far.any():
                np.maximum.at(lost, self.by_vertex.query(on[far], workers=-1)[1], stands_off[far])
            shape["lostMaxPct"] = round(float(lost.max()), 3)
            # How much of the new surface stands off that far (% of its points): a round can mend these and
            # still leave the worst spot where it was (the snowman's, a part gone), and then only this shows it.
            shape["offPct"] = round(100 * float(far.mean()), 3)
            lost = lost[self.unweld]  # back to the file's vertices

        # Points spread over the new surface by area, with the normal the light sees there.
        count = 50_000
        pick, bary = _spread(area, count)
        points = (tri[pick] * bary).sum(1)
        seen = (rn[rf[pick]] * bary).sum(1)
        facing = cross[pick] / area[pick, None].clip(1e-30)

        # The old surface nearby: the closest point on the faces found around it, preferring
        # faces on the same side (on a thin part the back face can be closer), and the normal
        # there blended from its corners as the light would. Candidate faces come two ways:
        # nearest face centres (right on dense meshes) and points spread over the surface by area
        # (on a long thin face a point can be far from its centre). Meshlab's own transfer
        # recomputes the normals, so it can't be used.
        _, by_centre = self.by_centre.query(points, k=min(16, len(self.of)), workers=-1)
        _, around = self.by_spread.query(points, k=16, workers=-1)
        near = np.hstack([by_centre.reshape(count, -1), self.spread_face[around]])
        k = near.shape[1]
        repeated = np.repeat(points, k, axis=0)
        closest = trimesh.triangles.closest_point(self.tri[near.reshape(-1)], repeated)
        dist = np.linalg.norm(closest - repeated, axis=1).reshape(count, k)
        same_side = np.einsum("nkd,nd->nk", self.cross[near], facing) > 0
        dist = np.where(same_side | ~same_side.any(1, keepdims=True), dist, np.inf)
        best = dist.argmin(1)
        face = near[np.arange(count), best]
        at = closest.reshape(count, k, 3)[np.arange(count), best]
        o_bary = trimesh.triangles.points_to_barycentric(self.tri[face], at)[:, :, None]
        old = (self.face_normals[face] * o_bary).sum(1)

        cos = np.einsum("nd,nd->n", seen, old) / (np.linalg.norm(seen, axis=1) * np.linalg.norm(old, axis=1)).clip(1e-12)
        angle = np.degrees(np.arccos(cos.clip(-1, 1)))
        # A point landing on a face of the original with no area has no blend of corners (NaN): left out, or
        # one such point turned the whole mean into NaN (the dragon at 10k, 2026-11-09).
        angle = angle[np.isfinite(angle)]
        deviation = {
            **shape,
            "normalMeanDeg": round(float(angle.mean()), 1),
            "normalP95Deg": round(float(np.percentile(angle, 95)), 1),
        }
        return deviation, lost


# What no one can see from outside: the body under armour plates, the inner sheet of a thin plate, shells
# inside shells. Generators leave a lot of it (the TRELLIS knight: over a quarter of its 670k triangles),
# and a cut spends triangles on it, then pushes it out through the plates over it: cut to 100k, 13% of the
# knight's triangles pierced another (0.2% in the original), spikes and dents up close; cut to 20k, 52%.
# Left out before the cut (99.6k triangles): 4.4% and 41%, the look at 100k 2.72 -> 0.76%, and the triangles
# go where they show. Also gone: a bottle's insides that broke through its glass when cut (look 35.8 -> 0%).
# A face is seen when, from one of HIDDEN_DIRECTIONS fixed directions on its front side, a ray from far off
# meets it first at its centre. Some faces show only through a narrow slit at angles between those, so
# everything within HIDDEN_RINGS rings of a seen face stays too. Drawn as a viewer does (back faces not
# drawn), 100 views of the knight at 100k: see-through pixels 245 before, 168 with 3 rings (one slit by the
# fist opened: 66 px from above), 104 with 5 (that one 1 px); 512 more directions near the seen ones, 97,
# at three times the time. A huge model gets fewer directions to stay within time; a model that moves
# keeps everything (a bend can open what rest hides).
HIDDEN_DIRECTIONS = 128
HIDDEN_DIRECTIONS_HUGE = 64
HIDDEN_HUGE_TRIS = 1_500_000
HIDDEN_RINGS = 5
HIDDEN_RINGS_AT_HOLES = 15  # around faces found showing through a cut (_game_prep)
SEE_THROUGH_HOLE_PX = 4  # a patch this big in one 384-px view is a hole (the knight's slit by the fist: 12)
SEE_THROUGH_MENDS = 3
# Texture in streaks on more than this much of the surface (game_look.torn), looked for only where the cut
# loosened UV seams to reach its budget: only then can it draw a texture across a gap. The pump's 1.6% at
# 20k showed plainly up close, the snowman's 5.9% and the Rodin knight's 4.9% at 50k came the same way;
# cuts that kept their seams read up to 1.2% (mech at 200k) from texture laid out unevenly, not streaks.
TORN_OK_PCT = 0.5
HIDDEN_MIN_SHARE = 0.005  # less than this left out isn't worth a step
HIDDEN_RAYS_PER_CALL = 1_500_000  # rays a process casts at once (a few hundred MB at most)
# libigl's caster keeps Python's lock: one core, ~0.7M rays a second (the necromutant's search took 112 s,
# threads changed nothing). Shared out over processes instead, past a size where starting them pays:
# 8 of them, 112 -> 24 s, the same faces seen; the dog 43 -> 13 s.
HIDDEN_PROCESSES = 8
HIDDEN_PROCESSES_FROM_TRIS = 200_000
# Each process holds its own copy of the model and builds its own search tree on it: 2.2 GB a process for a sphere of
# 5M triangles (2026-12-04), when four of them beside the job's own 3.9 GB took 12.6 GB. As many start as fit
# beside the job under TOOLS_MEMORY_GB; one that doesn't fit at all casts here, as a small model does.
HIDDEN_PROCESS_BYTES_PER_TRI = 470
_HIDDEN: dict[tuple, dict[str, Any]] = {}  # per job: the original's file → what of it is hidden, how tangled

# Spikes up close: triangles of a cut piercing other triangles of it (tangledPct, % of its triangles, over
# the original's own). The six-view look missed them: the knight at 100k looked 2.7% off, yet clay up close
# its plates were torn. Eye-marked baked cuts sit at 0.2-3.4% over originals with none (camera, drill,
# watch, mech, scorpion, 5k-20k, crumpled or fine). The knight baked, marked by eye (2026-10-27): 20k at 30%
# spotted (black blotches where the bake met the wrong layer), 35k at 10.8% and 50k at 4.5% fine; cut plain
# to 100k at 13.2% fine as textured, 30k at 41% "crumpled, with holes" bare in Mixamo. Over this, the auto
# budget takes the next rung. One model's marks: provisional.
TANGLED_OK_PCT = 15.0


def _job_cache(in_path: Path) -> dict[str, Any]:
    stat = in_path.stat()
    return _HIDDEN.setdefault((str(in_path), stat.st_mtime_ns, stat.st_size), {})


def _tangled(V, F) -> float:
    """% of the triangles that pierce another one of the same model."""
    import numpy as np
    import pymeshlab

    ms = pymeshlab.MeshSet()
    ms.add_mesh(pymeshlab.Mesh(np.asarray(V, np.float64), np.asarray(F, np.int32)))
    ms.meshing_merge_close_vertices(threshold=pymeshlab.PercentageValue(0.0001))  # UV seams split corners
    count = ms.current_mesh().face_number()
    ms.compute_selection_by_self_intersections_per_face()
    return round(100 * ms.current_mesh().selected_face_number() / max(count, 1), 2)


def _original_tangled(in_path: Path) -> float:
    """How tangled the part of the original a cut keeps is, worked out once per job."""
    cache = _job_cache(in_path)
    if "tangled" not in cache:
        original = _shaded(in_path)
        cache["tangled"] = _tangled(*_visible(original, _hidden(in_path, original))[:2])
    return cache["tangled"]


def _tangled_over(in_path: Path, cut_path: Path) -> dict[str, float]:
    """How tangled a cut is, and, when that's over the limit, its original: only then can the original's
    own tangles change the verdict (8 s on a 1.5M-triangle model, spared for most)."""
    measured = {"tangledPct": _tangled(*_shaded(cut_path)[:2])}
    if measured["tangledPct"] > TANGLED_OK_PCT:
        measured["originalTangledPct"] = _original_tangled(in_path)
    return measured


def _sphere(k: int):
    """k directions spread evenly over the sphere (a Fibonacci spiral: the same every run)."""
    import numpy as np

    i = np.arange(k) + 0.5
    phi = np.arccos(1 - 2 * i / k)
    theta = np.pi * (1 + 5**0.5) * i
    return np.stack([np.cos(theta) * np.sin(phi), np.cos(phi), np.sin(theta) * np.sin(phi)], 1)


_RAYS: dict[str, Any] = {}  # the mesh a ray-casting process casts against, and its face centres


def _rays_start(V, F) -> None:
    import numpy as np

    _RAYS.clear()
    if len(F):
        _RAYS.update(V=V, F=F, centre=V[F].mean(1), span=float(np.linalg.norm(V.max(0) - V.min(0))))


def _rays_open(folder: str) -> None:
    """A ray-casting process's start: the model from the files _seen_faces left in `folder`, mapped, not sent."""
    import numpy as np

    _rays_start(np.load(os.path.join(folder, "V.npy"), mmap_mode="r"), np.load(os.path.join(folder, "F.npy"), mmap_mode="r"))


def _rays_seen(asked):
    """Of the faces asked, each with a direction, (face numbers, direction) pairs, the ones met first at
    their centre from that direction: one cast, one search tree. Sent numbers, not rays, so a process
    gets a few MB a call."""
    import igl.embree
    import numpy as np

    V, F, centre, span = _RAYS["V"], _RAYS["F"], _RAYS["centre"], _RAYS["span"]
    todo = np.concatenate([t for t, _ in asked])
    ray = np.concatenate([np.repeat(d[None], len(t), 0) for t, d in asked])
    hit = igl.embree.line_mesh_intersection(centre[todo] + ray * 2 * span, -ray, V, F)
    face = hit[:, 0].astype(np.int64)
    ok = face == todo
    other = ~ok & (face >= 0)  # met first on a twin of the same spot (a duplicate face): seen too
    if other.any():
        w = np.stack([1 - hit[other, 1] - hit[other, 2], hit[other, 1], hit[other, 2]], 1)
        at = (V[F[face[other]]] * w[:, :, None]).sum(1)
        ok[other] = np.linalg.norm(at - centre[todo[other]], axis=1) < span * 1e-5
    return todo[ok]


def _native_seen_faces(V, F, directions: int, *, compact=True):
    """Static pilot only. One read-only Embree scene shared by all casting threads."""
    import ctypes as ct
    import numpy as np

    if not len(F):
        return np.empty(0, dtype=bool)
    vertices = np.require(V, dtype=np.float64, requirements=["C", "A"])
    faces = np.require(F, dtype=np.int64, requirements=["C", "A"])
    views = np.ascontiguousarray(_sphere(directions), dtype=np.float64)
    if any(a.ndim != 2 or a.shape[1] != 3 for a in (vertices, faces, views)):
        raise ValueError("visibility expects three coordinates or indices per row")
    out = np.empty(len(faces), dtype=bool)
    span = float(np.linalg.norm(vertices.max(0) - vertices.min(0)))
    threads = min(16, len(os.sched_getaffinity(0)))  # same CPU budget as the static bake
    path = Path(__file__).resolve().parents[1] / "native/visibility/seen.so"
    try:
        cast = ct.CDLL(str(path)).seen_faces
    except (OSError, AttributeError) as exc:
        raise RuntimeError(f"cannot load native visibility: {exc}") from exc
    triples = np.ctypeslib.ndpointer(np.float64, ndim=2, flags="C_CONTIGUOUS,ALIGNED")
    indices = np.ctypeslib.ndpointer(np.int64, ndim=2, flags="C_CONTIGUOUS,ALIGNED")
    mask = np.ctypeslib.ndpointer(np.bool_, ndim=1, flags="C_CONTIGUOUS,WRITEABLE")
    cast.argtypes = [triples, ct.c_size_t, indices, ct.c_size_t, triples, ct.c_size_t,
                     ct.c_double, ct.c_int, ct.c_bool, mask, ct.POINTER(ct.c_char), ct.c_size_t]
    cast.restype = ct.c_int
    error = ct.create_string_buffer(512)
    if cast(vertices, len(vertices), faces, len(faces), views, len(views), span, threads,
            compact, out, error, len(error)):
        raise RuntimeError(error.value.decode(errors="replace"))
    return out


def _seen_faces(V, F, directions: int):
    """Which faces a ray from far off meets first at their centre, from one of `directions` directions on
    their front side (faces turned inwards were turned back before: _mended)."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    import numpy as np

    # The cores this process may use (a container can see the whole machine's), and the copies that fit in memory.
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    room = TOOLS_MEMORY_GB * 2**30 - _rss(os.getpid())
    fit = int(room // (HIDDEN_PROCESS_BYTES_PER_TRI * max(len(F), 1)))
    workers = min(HIDDEN_PROCESSES, cores, fit) if len(F) >= HIDDEN_PROCESSES_FROM_TRIS else 1
    workers = max(workers, 1)
    pool = folder = None
    if workers > 1:
        # The model goes to the processes as files they map, as joblib does with big arrays: sent as an argument it went
        # down the pipe to each in one write of tens of MB, which Windows refuses when memory is short (CPython bpo-3551:
        # ERROR_NO_SYSTEM_RESOURCES, seen as OSError 22); the process then read a truncated pickle and died, the pool
        # broke, the processes still starting lost their pipe (WinError 6), and the search went on in this one, 3x slower.
        folder = tempfile.mkdtemp(prefix="seen-")
        try:
            np.save(os.path.join(folder, "V.npy"), np.ascontiguousarray(V))
            np.save(os.path.join(folder, "F.npy"), np.ascontiguousarray(F))
            # spawn: the same everywhere, and no forking of a process that has threads
            pool = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"), initializer=_rays_open, initargs=(folder,))
        except (OSError, ValueError):
            pool = None
    # The processes start during the casting and take this process's environment. They cast rays and do no linear
    # algebra, so OpenBLAS gets one thread there, as joblib's loky gives its workers: with its default of a buffer for
    # each core, numpy's import alone commits 619 MB a process on a 24-thread machine (8 processes, 5 GB of commit for
    # nothing; Windows refuses memory once commit is used up, with several jobs at once).
    blas = os.environ.get("OPENBLAS_NUM_THREADS")
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    try:
        return _seen_faces_with(V, F, directions, pool, workers)
    finally:
        if blas is None:
            os.environ.pop("OPENBLAS_NUM_THREADS", None)
        else:
            os.environ["OPENBLAS_NUM_THREADS"] = blas
        _rays_start((), ())  # let the mesh go
        if pool is not None:
            pool.shutdown()
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def _seen_faces_with(V, F, directions: int, pool, workers: int):
    from concurrent.futures import BrokenExecutor

    import numpy as np

    _rays_start(V, F)
    normal = np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]])
    area2 = np.linalg.norm(normal, axis=1)
    normal = normal / area2[:, None].clip(1e-30)
    seen = area2 <= 0  # degenerate: draws as nothing, kept as it was
    # Several directions per call: each call builds its own search tree over the whole model (most of the
    # time on a 1.5M-triangle one). Seen is "from any direction", so batching changes nothing in the result.
    batch: list[tuple[Any, Any]] = []

    def cast():
        nonlocal pool
        if pool is not None:  # each process a share of every direction's faces
            split = [(np.array_split(t, workers), d) for t, d in batch]
            shares = [[(parts[w], d) for parts, d in split if len(parts[w])] for w in range(workers)]
            try:
                for found in pool.map(_rays_seen, [s for s in shares if s]):
                    seen[found] = True
            except (BrokenExecutor, OSError):
                # A process died (it can still run out of memory). Here in this process it is slower, and "seen from
                # any direction" comes out the same.
                pool = None
        if pool is None:
            seen[_rays_seen(batch)] = True
        batch.clear()

    for d in _sphere(directions):
        todo = np.flatnonzero(~seen & (normal @ d > 0.02))
        if len(todo):
            batch.append((todo, d))
        if sum(len(t) for t, _ in batch) >= HIDDEN_RAYS_PER_CALL * workers:
            cast()
    if batch:
        cast()
    return seen


def _constant_pbr(prim, mat):
    """Only material constants can bypass colour transfer. Vertex colours also vary."""
    pbr = mat.get("pbrMetallicRoughness", {})
    return ("COLOR_0" not in prim["attributes"] and not mat.get("extensions")
            and not any(k.endswith("Texture") for d in (mat, pbr) for k in d))


def _alpha_material(meta):
    """Only for the admitted single-primitive static geometry path."""
    prim = meta["meshes"][0]["primitives"][0]
    mat = meta["materials"][prim["material"]]
    return mat if mat.get("alphaMode") in ("MASK", "BLEND") else None


def _hidden(in_path: Path, original=None, also: tuple[int, ...] = (), *, native_visibility=False) -> dict[str, Any] | None:
    """What of the original no one sees, worked out once per job: the points (model space) whose every face
    is hidden, written for game.mjs to leave out triangles with all three corners on them, and which faces
    of `original` (`_shaded`) stay. `also`: faces (numbered as `_shaded` numbers them) found showing through
    a cut, kept with HIDDEN_RINGS_AT_HOLES rings around them. The rays are cast once; margins are grown
    from them. None for a model that moves or with next to nothing hidden."""
    import numpy as np
    from scipy import sparse

    cache = _job_cache(in_path)
    if ("found", also) in cache:
        return cache[("found", also)]
    found = None
    if not _animated(in_path):
        if "seen" not in cache:
            original = original or _shaded(in_path)
            V, F = original[0], np.asarray(original[1], np.int64)
            # Rings over shared positions: a UV seam splits a vertex, not the surface.
            _, spot = np.unique(V, axis=0, return_inverse=True)
            spot = spot.reshape(-1)
            first = np.zeros(spot.max() + 1, np.int64)
            first[spot[::-1]] = np.arange(len(spot))[::-1]
            monitor.stage("visibility")
            if native_visibility and _alpha_material(_glb_json(in_path)):
                # Opaque first-hit rays cannot decide visibility behind glass or cutouts.
                seen = np.ones(len(F), dtype=bool)
            else:
                cast = _native_seen_faces if native_visibility else _seen_faces
                seen = cast(V, F, HIDDEN_DIRECTIONS_HUGE if len(F) > HIDDEN_HUGE_TRIS else HIDDEN_DIRECTIONS)
            monitor.stage("hidden")
            cache.update(
                seen=seen,
                corners=spot[F],
                spots=np.asarray(V[first], np.float32),
                touches=sparse.csr_matrix((np.ones(F.size, np.float32), (np.repeat(np.arange(len(F)), 3), spot[F].reshape(-1))), shape=(len(F), spot.max() + 1)),
            )
        touches = cache["touches"]

        def grown(faces, by):
            for _ in range(by):
                faces = faces | ((touches @ ((touches.T @ faces.astype(np.float32)) > 0).astype(np.float32)) > 0)
            return faces

        seen = grown(cache["seen"], HIDDEN_RINGS)
        if also:  # where a cut showed through: the hole opens at the edge of what was left out, so far around
            near = np.zeros(len(seen), bool)
            near[list(also)] = True
            seen |= grown(near, HIDDEN_RINGS_AT_HOLES)
        shown = (touches.T @ seen.astype(np.float32)) > 0
        stays = ~(~shown[cache["corners"]]).all(1)
        if (~stays).mean() >= HIDDEN_MIN_SHARE:
            fd, name = tempfile.mkstemp(suffix=".f32")
            os.close(fd)
            Path(name).write_bytes(cache["spots"][~shown].tobytes())
            found = {"file": name, "stays": stays, "faces": int((~stays).sum())}
    cache[("found", also)] = found
    return found


def _forget_hidden(in_path: Path) -> None:
    for key in [k for k in _HIDDEN if k[0] == str(in_path)]:
        for value in _HIDDEN.pop(key).values():
            if isinstance(value, dict) and value.get("file"):
                Path(value["file"]).unlink(missing_ok=True)


def _visible(original, found):
    """The original without the faces game.mjs leaves out, vertices renumbered: what a cut is measured against."""
    import numpy as np

    if not found:
        return original
    V, F, N, own = original
    F = np.asarray(F)[found["stays"]]
    used, F = np.unique(F, return_inverse=True)
    return V[used], F.reshape(-1, 3), N[used], None if own is None else own[used]


def _keep_file(original, kept) -> bytes:
    """The vertices to keep, as game.mjs finds them: by where their mesh holds them."""
    import numpy as np

    at = original[0] if original[3] is None else original[3]
    return np.asarray(at[kept], dtype=np.float32).tobytes()


def _looks_closer(in_path: Path, new: tuple[Path, list[float]], old: tuple[Path, list[float]], looked: dict[str, float]) -> bool:
    """Whether a cut looks closer to the original than another, by its light and shape alone (lightPct of
    the six views: the same for a cut to be baked, whose textures don't hold yet). For the rounds where the
    shape measures pull two ways: the dragon's second round brought the whole 7% closer and its worst spot
    8% further, turned down; where it was kept, the dragon looked 17.3% off instead of 19.5%."""
    from studio_bridge.game_look import compare as look

    for path, shift in (new, old):
        if str(path) not in looked:
            looked[str(path)] = look(in_path, path, shift)["lightPct"]
    return looked[str(new[0])] < looked[str(old[0])]


# Parts a cut to a budget lost: where an original vertex ends up over KEEP_LOST_PCT of the model's size
# from the new surface (antennas, rocket tips, thin barrels). Up to KEEP_ROUNDS times a vertex is kept at
# the worst spots and the model cut again with the same budget: fixing one spot can open another.
# Mech at 10k: an antenna gone (5.17%) -> 0.93%, vertices over 0.5% off 8714 -> 2605; scorpion 7.85 -> 1.69%.
# Also where the new surface stands off the original by more: the same 0.5% is how far the bake looks (bake.py REACH).
KEEP_LOST_PCT = 0.5
KEEP_ROUNDS = 3


def _lost_detail(original, lost, target_tris: int, kept):
    """More vertices to keep where a cut lost the most: the farthest of each lost spot, spaced at least
    1% of the model's size apart and from those already kept. All of them together stay within 2% of
    the triangle budget, half of what is left going each round, so later rounds have room for what
    they find."""
    import numpy as np

    ov = original[0]
    size = float((ov.max(0) - ov.min(0)).max()) or 1.0
    order = np.argsort(-lost)
    order = order[lost[order] > KEEP_LOST_PCT][:50_000]
    room = max(20, target_tris // 50) - len(kept)
    chosen: list[int] = list(kept)
    added = 0
    for v in order:
        if added >= max(1, room // 2) or room <= 0:
            break
        if not chosen or np.linalg.norm(ov[chosen] - ov[v], axis=1).min() > 0.01 * size:
            chosen.append(int(v))
            added += 1
    return chosen[len(kept):]


# A rigged or morphing model with clips is also looked at moving: POSE_FRAMES frames through each of its
# first POSE_CLIPS clips (tools_node/pose.mjs, three.js). A cut that stands right can still break where it
# bends: CesiumMan at 2000 triangles, 0.30% off at rest, 1.70% in its walk.
POSE_FRAMES = 6
POSE_CLIPS = 3
# A model that moves is seen moving: a round that mends its frames may cost a little at rest. The fox at 300
# triangles: worst frame 5.7 -> 1.93%, the mean at rest 0.135 -> 0.177%.
MOVING_REST_SLACK = 1.35
# A near-whole cut sits so close at rest that the ratio alone forbids every mend: the fox at 500 of 576
# triangles, worst frame 1.87 -> 0.58% turned down for a rest mean of 0.002 -> 0.003%. Up to this much
# more (% of size, a third of a millimetre on a 1.8 m figure) the ratio doesn't apply.
MOVING_REST_EPS_PCT = 0.02
# How much more a cut may be off moving than at rest (bendPct, % of size) before the auto budget gives it
# more triangles. Provisional, not marked by eye yet: cuts that look right sit at 0.1-0.9 (CesiumMan 1000
# baked 0.88, BrainStem 15000 0.32, fox 450 baked 0.91), ones that don't at 1.4-2.9 (CesiumMan 1000 plain
# 1.41, fox 300 1.78, fox 150 2.89).
MOVING_BEND_OK_PCT = 1.0


def _animated(path: Path) -> bool:
    gltf = _glb_json(path)
    moving_parts = gltf.get("skins") or any(p.get("targets") for m in gltf.get("meshes", []) for p in m.get("primitives", []))
    return bool(gltf.get("animations")) and bool(moving_parts)


def _poses(path: Path):
    """Faces, the file's own vertex positions, the rest pose and every frame (world space), from pose.mjs."""
    import numpy as np

    node = shutil.which("node")
    if not node:
        raise RuntimeError("no node here to pose the model")
    fd, prefix = tempfile.mkstemp()
    os.close(fd)
    try:
        done = subprocess.run(
            [node, str(TOOLS_NODE / "pose.mjs"), str(path), prefix, str(POSE_FRAMES), str(POSE_CLIPS)],
            capture_output=True,
            text=True,
            timeout=600,
        )
        lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
        if done.returncode != 0 or not lines:
            raise RuntimeError(f"could not pose the model: {done.stderr.strip()[-300:]}")
        n = json.loads(lines[-1])["vertices"]
        faces = np.fromfile(prefix + ".u32", dtype=np.uint32).reshape(-1, 3)
        stack = np.fromfile(prefix + ".f32", dtype=np.float32).reshape(-1, n, 3)
        return faces, stack[0], stack[1].astype(np.float64), stack[2:].astype(np.float64)
    finally:
        for path_ in (prefix, prefix + ".u32", prefix + ".f32"):
            Path(path_).unlink(missing_ok=True)


class _Moves:
    """The original in its clips, posed once per job, to measure cuts against frame by frame."""

    def __init__(self, path: Path):
        self.faces, self.raw, self.rest, self.frames = _poses(path)
        self.size = float((self.rest.max(0) - self.rest.min(0)).max()) or 1.0

    def compare(self, cut_path: Path):
        """How far each original vertex ends up from the cut's surface in the worst of the frames (% of
        size), the mean and max of that, and bendPct: the most any vertex is further off moving than at rest,
        what bending alone breaks (a spot the cut rounds off at rest is the look's to judge, not this)."""
        import numpy as np
        import pymeshlab

        faces, _, rest, frames = _poses(cut_path)
        offset = rest.min(0) - self.rest.min(0)  # game_prep stood the cut on the floor

        def apart(mine, theirs):
            ms = pymeshlab.MeshSet()
            ms.add_mesh(pymeshlab.Mesh(mine, self.faces.astype(np.int32)))
            ms.add_mesh(pymeshlab.Mesh(theirs - offset, faces.astype(np.int32)))
            ms.get_hausdorff_distance(sampledmesh=0, targetmesh=1, samplevert=True, sampleface=False, samplenum=len(mine), savesample=True,
                                      maxdist=_reach_all(mine, theirs - offset))
            saved = {ms.mesh(i).label(): ms.mesh(i).vertex_matrix() for i in range(2, ms.mesh_number())}
            sampled, nearest = saved["Hausdorff Sample Point"], saved["Hausdorff Closest Points"]
            if sampled.shape != mine.shape or not np.allclose(sampled, mine, atol=1e-6 * self.size):
                raise RuntimeError("meshlab changed the order of the posed vertices")
            return np.linalg.norm(sampled - nearest, axis=1)

        at_rest = apart(self.rest, rest)
        worst = np.zeros(len(self.rest))
        for mine, theirs in zip(self.frames, frames):
            worst = np.maximum(worst, apart(mine, theirs))
        lost = worst / self.size * 100
        bend = (worst - at_rest).max(initial=0.0) / self.size * 100
        return {"meanPct": round(float(lost.mean()), 3), "maxPct": round(float(lost.max()), 2), "bendPct": round(float(bend), 2)}, lost


def _game_mjs(in_path: Path, out_path: Path, job: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    if not node or not (TOOLS_NODE / "game.mjs").is_file():
        raise RuntimeError("no gltf-transform here to prepare the model")
    cmd = [node, str(TOOLS_NODE / "game.mjs"), str(in_path), str(out_path), json.dumps(job)]
    if job.get("geometry"):
        # The Python bridge and its native children must stop with Node, even on timeout.
        with tempfile.TemporaryDirectory(prefix="geometry-") as work:
            env = {**os.environ, "PW_GAME_WORK": work, "PW_GAME_PYTHON": sys.executable}
            monitor.stage("geometry")
            done = _run_tree(cmd, None, 600, env)
    else:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        monitor.failure(f"exit_{done.returncode}")
        raise RuntimeError(f"could not prepare the model: {done.stderr.strip()[-300:]}")
    # The result is the last line; anything a library printed before it is not ours to parse.
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise RuntimeError(f"could not prepare the model: no result ({done.stdout.strip()[-200:]})")
    result = json.loads(lines[-1])
    if result["after"]["triangles"] == 0:
        raise ValueError("could not read the model's geometry")
    return result


BAKE_LIMIT_S = 900  # Blender and bake.mjs together
# Ambient occlusion baked into the kept textures (tools_node/bake.mjs): how far its rays look, as a share of the
# original's box diagonal. Substance's default (a tenth), as engines read glTF's occlusion map (indirect light only).
# A model is baked in one pose: on a skinned one a limb's shadow on the body would stay where the limb has gone, so
# only parts on the same bone or the next one shade each other there (bake.mjs, P.meshSkin), as an artist's bake
# groups would. One moved by morph targets alone has no parts to tell: its rays look no farther than small folds and
# gaps (3 %), a chosen number (none of the 45 generated test models has morphs).
AO_FAR, AO_FAR_MORPHS = 0.1, 0.03


def _blender() -> str | None:
    """Blender for baking: BLENDER_BIN, else one on the PATH; None where there is none (the tools image)."""
    return os.getenv("BLENDER_BIN") or shutil.which("blender")


def _geometry_blender():
    private = Path("/opt/blender/blender")
    return str(private) if private.is_file() else _blender()


def _without_skin(path: Path, labelled: bool = False) -> Path:
    """A copy of the model for Blender to read without its skin; the file itself when it has none (and not `labelled`). Blender's
    importer moves a skinned mesh into its bind pose, and wherever that isn't the file's own axes graft.mjs can't
    find the triangles it baked (CesiumMan exported from Blender: 0 of 300, so no budget could be baked). Without
    the skin every vertex stays where the file has it: the model at rest. CesiumMan 2000, fox 300 and BrainStem
    15000 bake level with their bind pose (0 and 0, 10.47 and 10.51, 6.25 and 6.27% off, 2026-11-05)."""
    gltf = _glb_json(path)
    if not labelled and not any("skin" in node for node in gltf.get("nodes", [])):
        return path
    for node in gltf.get("nodes", []):
        node.pop("skin", None)
    # `labelled`: each mesh named by its place in the file, so graft.mjs finds a triangle among its own mesh's baked
    # corners (meshes of one shape took each other's UVs, NegativeScaleTest 2026-12-04). Blender keeps a mesh's name.
    for i, mesh in enumerate(gltf.get("meshes", []) if labelled else []):
        mesh["name"] = f"polylab_light_mesh_{i}"
    body = json.dumps(gltf, separators=(",", ":")).encode()
    body += b" " * (-len(body) % 4)
    with open(path, "rb") as fh:
        head = fh.read(20)
        fh.seek(20 + struct.unpack("<I", head[12:16])[0])
        rest = fh.read()
    fd, name = tempfile.mkstemp(suffix=".glb")
    with os.fdopen(fd, "wb") as fh:
        fh.write(head[:8] + struct.pack("<I", 20 + len(body) + len(rest)) + struct.pack("<I", len(body)) + head[16:20] + body + rest)
    return Path(name)


def _both_sides(path: Path, sheets: bool = False) -> Path:
    """A copy of the model for Blender where a triangle lying on another one's three vertices has vertices of its own, or
    Blender drops one of the two (tools_node/pairs.mjs); the file itself when it has none. `sheets`: every sheet has
    vertices of its own where sheets met in shared ones, or their smooth normals point into the wall."""
    fd, name = tempfile.mkstemp(suffix=".glb")
    os.close(fd)
    out = Path(name)
    done = subprocess.run([shutil.which("node") or "node", str(TOOLS_NODE / "pairs.mjs"), str(path), str(out), *(["sheets"] if sheets else [])],
                          capture_output=True, text=True, timeout=600)
    if done.returncode == 0 and out.stat().st_size:
        return out
    out.unlink(missing_ok=True)
    if done.returncode != 0:
        raise RuntimeError(f"could not ready the model for the bake: {done.stderr.strip()[-300:]}")
    return path


class _BakeTooLong(RuntimeError):
    """A bake ran out of its time: a bigger budget won't do better, and neither will the same one again."""


# Material extensions that change nothing in the maps baked (base colour, roughness, metalness, glow, normals).
BAKE_PLAIN_EXTENSIONS = {"KHR_materials_specular", "KHR_materials_ior"}


def _blender_bakes(meta: dict[str, Any], normal_only: bool) -> str | None:
    """What of this model tools_node/bake.mjs can't read and Blender's importer can, so Blender bakes it; None: nothing."""
    if any(p.get("mode", 4) != 4 for m in meta.get("meshes", []) for p in m.get("primitives", [])):
        return "strips, fans, lines or points"
    if any("EXT_mesh_gpu_instancing" in n.get("extensions", {}) for n in meta.get("nodes", [])):
        return "instances"
    if normal_only and not meta.get("textures"):
        return None  # its materials stay as they are
    if any(set(t.get("extensions", {})) - {"EXT_texture_webp"} for t in meta.get("textures", [])):
        return "a texture format"
    for m in meta.get("materials", []):
        odd = set(m.get("extensions", {})) - BAKE_PLAIN_EXTENSIONS
        if odd:
            return ", ".join(sorted(odd))
        pbr = m.get("pbrMetallicRoughness", {})
        for t in (pbr.get("baseColorTexture"), pbr.get("metallicRoughnessTexture"), m.get("normalTexture"), m.get("emissiveTexture")):
            if t and (t.get("texCoord") or t.get("extensions")):
                return "a second set of UVs or a texture transform"
    return None


def _bake(in_path: Path, out_path: Path, shift: list[float], size: int, high: Path | None = None, quick: bool = False,
          fill: bool = False, height: bool = False, far: float = 0.0, geometry: dict | None = None) -> dict[str, Any]:
    """Bake the original's look onto the cut in place: Blender (tools_blender/bake.py) makes new UVs and
    bakes base colour, roughness, metalness and a normal map carrying the shape the cut took away, then
    tools_node/graft.mjs puts them into the cut itself, so its nodes, skins, clips and morph targets stay
    as they were. Deterministic: Cycles on the CPU, fixed seed and samples (two runs, the same bytes).
    `high`: the original already unpacked, when the caller bakes several times. `quick`: for the budget search,
    the normal map without its doubled size: the look reads the same (mech 6.13, knight 0.68 and 0.69, pistol 1.09),
    for less time and memory. The kept bake (not `quick`) first turns the cut's diagonals to lie on the original
    better (game_turn), then smooths steps the original has not got, thin dark lines (game_steps), keeps both
    faces of parts cut flat (_both_sides) and bakes again what met the back of a sheet (bake.py, backs). The search's
    quick bakes skip all four, so their numbers stay as they were. `fill`: paint the empty texture between islands
    too (bake.py), for the far LOD levels' small textures. `height`: also a height map for parallax (bake.py), returned
    as info["height"] with its file ("path", the caller's to keep or delete) and the depth Godot's parallax wants.
    `far`: how far the cut stands off the original at most, as a share of its size: holes the rays left empty are baked
    again with longer ones, up to that (bake.py, far). The rays are cast by tools_node/bake.mjs, Blender only unwraps;
    the height map and what _blender_bakes names are Blender's whole. The quick bakes went to bake.mjs too (2026-12-07):
    on 17 search looks over 11 models (dog to statue) the judge's verdict was the same every time, its numbers within
    0.05 but the statue's 6.75 -> 6.32 (both under 7), and a look took half the time (882 -> 422 s in all). Whole auto
    jobs on a quiet PC: dog 195 -> 173 s, mech 174 -> 155, bust 216 -> 194; the same rungs looked at, the same bytes out."""
    turned = steps = None
    if not quick and geometry is None:
        from studio_bridge.game_steps import load_original, smooth_steps
        from studio_bridge.game_turn import turn_diagonals

        original = load_original(in_path, shift)
        turned = turn_diagonals(in_path, out_path, shift, original)
        steps = smooth_steps(in_path, out_path, shift, original)
        del original
    plain = high or _unpacked(in_path)
    work = Path(tempfile.mkdtemp(prefix="bake-"))
    fd, name = tempfile.mkstemp(suffix=".glb")
    os.close(fd)
    baked = Path(name)
    heavy_copy, light_copy = _without_skin(plain), _without_skin(out_path, labelled=True)
    both = light_copy
    heavy_both = heavy_copy
    try:
        if not quick:
            both, heavy_both = _both_sides(light_copy, sheets=True), _both_sides(heavy_copy)
        gltf = _glb_json(in_path)
        alpha = _alpha_material(gltf) if geometry is not None else None
        constant = False
        if geometry is not None:
            prim = gltf["meshes"][0]["primitives"][0]
            source = gltf["materials"][prim["material"]]
            constant = _constant_pbr(prim, source)
        normal_only = geometry is None and not _has_colour(gltf)
        own = not height and _blender_bakes(_glb_json(heavy_both), normal_only) is None
        settings = {"size": size, "shift": shift, "tangents": str(TOOLS_NODE / "tangents.mjs"), "normalOnly": normal_only,
                    **({"normalSuper": 1} if quick else {"backs": True}), **({"fill": True} if fill else {}),
                    **({"height": True} if height else {}), **({"far": far} if far and not quick else {}), **({"unwrapOnly": True} if own else {})}
        if geometry is not None:
            settings["staticGeometry"] = True
            settings["rgba"] = alpha is not None
        if not quick:  # the search's looks are judged without it (game_look draws no occlusion), so they skip it
            morphs = any(p.get("targets") for m in gltf.get("meshes", []) for p in m.get("primitives", []))
            settings["ao"] = AO_FAR_MORPHS if morphs and not gltf.get("skins") else AO_FAR
            if gltf.get("skins"):  # a mesh's skin, by the mesh's index: the bake's copy has lost its nodes' skins
                settings["meshSkin"] = {}
                for node in gltf.get("nodes", []):
                    if "skin" in node and "mesh" in node:
                        settings["meshSkin"].setdefault(str(node["mesh"]), node["skin"])
        files = [str(heavy_both), str(both), str(work)]
        if geometry is not None and (not own or normal_only):
            raise RuntimeError("geometry requires full colour bake.mjs")
        commands = [[_geometry_blender() if geometry is not None else _blender(), "-b", "--factory-startup", "--python-exit-code", "1", "-P", str(TOOLS_BLENDER / "bake.py"), "--", *files, json.dumps(settings)]]
        if own:
            if constant:
                # The UV command above stays identical. Only trace the normal transfer.
                settings.update(normalOnly=True, ao=0)
            commands.append([shutil.which("node") or "node", str(TOOLS_NODE / "bake.mjs"), files[0], files[2], json.dumps(settings)])
        started = time.monotonic()
        for i, command in enumerate(commands):
            monitor.stage("uv" if i == 0 else "bake")
            stage_start = time.monotonic()
            try:  # the whole tree: Blender's own node helpers go with it
                done = _run_tree(command, None, max(1, BAKE_LIMIT_S - (time.monotonic() - started)), None)
            except subprocess.TimeoutExpired:  # a RuntimeError, so the plain cut is kept (_best_of)
                raise RuntimeError(f"could not bake the textures in {BAKE_LIMIT_S // 60} minutes") from None
            lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
            if done.returncode != 0 or not lines:
                if geometry is not None:
                    monitor.failure(f"exit_{done.returncode}" if done.returncode else "missing_report")
                if geometry is None:
                    raise RuntimeError(f"could not bake the textures: {(done.stderr or done.stdout).strip()[-300:]}")
                raise RuntimeError(f"could not bake the textures ({Path(command[0]).name}, exit {done.returncode}): "
                                   f"{(done.stderr or done.stdout).strip()[-300:]}")
            if geometry is not None:
                if i == 0:
                    geometry["repairedNormals"] = json.loads(lines[-1])["unwrap"]["repairedNormals"]
                geometry[("uvSec", "bakeSec")[i]] = time.monotonic() - stage_start
        info = json.loads(lines[-1])["bake"]
        if own:
            info["seconds"] = round(time.monotonic() - started, 1)  # with the unwrap
        stage_start = time.monotonic()
        graft_args = ["quick"] if quick else []
        if geometry is not None:
            # game.mjs drops the old material with its UVs. Keep emission separate from albedo.
            options = dict(doubleSided=source.get("doubleSided", False))
            if "emissiveTexture" in source and any(source.get("emissiveFactor", [])):
                if not info.get("rawEmission"):
                    raise RuntimeError("missing native emission pass")
                options["factor"] = source["emissiveFactor"]
                graft_args = ["emission", json.dumps(options)]
            if constant:
                if not info.get("normalOnly") or info.get("aoRays") != 0:
                    raise RuntimeError("expected only normal transfer for constant PBR")
                pbr = source.get("pbrMetallicRoughness", {})
                options.update({k: pbr[k] for k in ("baseColorFactor", "roughnessFactor", "metallicFactor") if k in pbr})
                options.update({k: source[k] for k in ("emissiveFactor", "alphaMode", "alphaCutoff") if k in source})
                graft_args = ["constant", json.dumps(options)]
            elif alpha:
                pbr = source.get("pbrMetallicRoughness", {})
                options.update(alphaMode=alpha["alphaMode"], alphaCutoff=source.get("alphaCutoff", .5),
                               baseColorFactor=pbr.get("baseColorFactor", [1, 1, 1, 1]))
                graft_args = ["rgba", json.dumps(options)]
        monitor.stage("graft")
        grafted = subprocess.run(
            [shutil.which("node") or "node", str(TOOLS_NODE / "graft.mjs"), str(out_path), str(work), str(baked), *graft_args],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if grafted.returncode != 0:
            monitor.failure(f"exit_{grafted.returncode}")
            raise RuntimeError(f"could not put the baked textures on the model: {grafted.stderr.strip()[-300:]}")
        if geometry is not None:
            geometry["graftSec"] = time.monotonic() - stage_start
            count = _triangles_in_file(baked)
            if (info.get("by") != "bake.mjs" or info.get("size") != size
                    or not 0 < count <= geometry["targetTris"] or count != _triangles_in_file(out_path)):
                raise RuntimeError("unexpected texture size or triangle count after graft")
        monitor.stage("finalize")
        shutil.copyfile(baked, out_path)
        lines = [line for line in grafted.stdout.splitlines() if line.startswith("{")]
        if lines:
            info["vertexCacheMisses"] = json.loads(lines[-1])["graft"].get("vertexCacheMisses")
        if turned is not None:
            info["diagonalsTurned"] = turned["turned"]
        if steps is not None:
            info["stepsSmoothed"] = steps["moved"]
        if info.get("height") and (work / "height.png").is_file():
            fd, kept = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            shutil.copyfile(work / "height.png", kept)
            h = info["height"]
            depth = -h["low"]  # white: the light surface, black: this far under it
            # Godot's parallax moves the texture by heightmap_scale / 100 UV units at black: that depth in UV units
            info["height"] = {"path": kept, "depthMm": round(depth * 1000, 3), "uvPerUnit": round(h["uvPerUnit"], 4),
                              "godotScale": round(100 * depth * h["uvPerUnit"], 4), "missedTexels": h["missedTexels"]}
        else:
            info.pop("height", None)
        return info
    except subprocess.TimeoutExpired as exc:
        raise _BakeTooLong(f"baking took over {exc.timeout:g} s") from exc
    except OSError as exc:  # no Blender where it should be, no room on the disk
        raise RuntimeError(f"could not bake the textures: {type(exc).__name__}") from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)
        for path in {baked, plain, heavy_copy, light_copy, both, heavy_both} - {in_path, high, out_path}:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


# The auto budget, set by eye (2026-10-26): on the six bench models a person marked the first budget that
# looks fine in a game. Below 20k every model looked crumpled however few pixels differed, so 20k is the
# floor for a detailed model (a simple one may go under it: below); above it, the budget grows until no more than 5.5% of the
# picture differs at a glance (game_look.noticeablePct). That reproduces all six marks: camera, drill and
# watch 20k, mech and scorpion 35k, the sword untouched. With normal-map baking the floor should come down.
AUTO_FLOOR_TRIS = 20000
# 27k: from the floor up no step is over x1.35 (35k -> 42k -> ... are x1.2-1.33), where 20k -> 35k was x1.75: a model
# whose 20k cut failed went to 35k with nothing between (ABeautifulGame: 17.6k too tangled, then 31.3k, 2026-12-04).
# The marks by eye stand: 27k only gives a pick between two rungs already judged.
AUTO_BUDGETS = (20000, 27000, 35000, 42000, 50000, 60000, 75000, 100000, 150000, 200000)
NOTICEABLE_OK_PCT = 5.5

# What looked crumpled under 20k was the shading, not the outline: camera and drill at 10k differ in 1-2% of
# the picture, but light falls on them 3.79 and 4.53% off the original, against 2.66 and 2.8% at the 20k the
# eye passed (2026-10-28, current cut). So a simple model may go under the floor, down to 2k, while its
# shading stays as close as theirs did at 20k: lowpoly and spellbook 10k (0.93, 0.47%) do, the pistol 10k
# (3.68%) doesn't. Every bench mark under 20k is over 3.79%.
AUTO_LOW_BUDGETS = (2000, 5000, 10000)
LOW_LIGHT_OK_PCT = 3.0
# Creases the original hasn't (game_look.CREASE), share of the surface. Marked by eye in clay (2026-10-29):
# crumpled at 3.43-7.98% (Pixal3D knight 20k/50k, TRELLIS statue 100k), fine up to 1.43% (TRELLIS armor
# and chest 20k, statue 200k, Pixal3D knight 100k); 2.5 sits between. The Hi3DGen dog at 20k read 1.06%
# and looked bad all the same: its wrinkles went flat, which a bake gives back and creases don't count.
# Judged at 384 px, so for regular and hero; background (128 px) keeps its look alone.
CREASE_OK_PCT = 2.5

# What the model is for decides how big it shows on screen, so how much of it can be seen: the look is
# judged at that size (px per view side). Marked by eye on the bench models (2026-10-26):
# - "regular" is the calibration above;
# - "hero" (a close-up) got exactly the same marks as regular, so it is regular;
# - "background" (a prop far off, judged at 128 px): camera and drill fine at 5k, mech, scorpion and watch at
#   20k, watch 10k not. One threshold can't hold all six (mech 20k 8.82% fine, watch 10k 8.89% not,
#   scorpion 20k 10.97% fine), so it errs on the side of looks: 8.85%, scorpion gets 35k.
# With baking (bake: true) a normal map carries the shape the cut takes away, so the ladder starts lower.
# Baked cuts marked by eye (2026-10-26), regular: fine at camera 5k (1.13%), drill 5k (1.89%), watch 10k
# (4.67%), mech 10k (6.64%), scorpion 20k (6.32%); crumpled at watch 5k (9.18%), mech 5k (14.95%),
# scorpion 10k (13.84%). Any threshold from 6.7 to 9.1% splits them; 7% keeps to the safe side.
# Background with baking is not marked yet: its plain threshold stands in.
PURPOSES: dict[str, dict[str, Any]] = {
    "regular": {"res": 384, "floor": AUTO_LOW_BUDGETS[0], "okPct": NOTICEABLE_OK_PCT, "ladder": (*AUTO_LOW_BUDGETS, *AUTO_BUDGETS),
                "lightFloor": AUTO_FLOOR_TRIS, "lowLightPct": LOW_LIGHT_OK_PCT, "creaseOkPct": CREASE_OK_PCT, "bakeFloor": 5000, "bakeOkPct": 7.0, "bakeLadder": (5000, 10000, *AUTO_BUDGETS)},
    "background": {"res": 128, "floor": 5000, "okPct": 8.85, "ladder": (5000, 10000, 20000, 35000, 50000, 100000),
                   "bakeFloor": 2000, "bakeOkPct": 8.85, "bakeLadder": (2000, 5000, 10000, 20000, 35000, 50000, 100000)},
}
PURPOSES["hero"] = PURPOSES["regular"]


def _purpose(params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    name = str(params.get("purpose") or "regular")
    return (name, PURPOSES[name]) if name in PURPOSES else ("regular", PURPOSES["regular"])


# A quick cut (no second pass) a little over the threshold is looked at again as the full game_prep makes
# it: the marks were made on full cuts, and the second pass can bring a borderline cut back under.
RECHECK_MARGIN = 1.15

# More of the picture than this off at the finest details (game_look.close_up): a rung up. Marked by eye, there.
# Checked again when the close cameras moved outside the model (2026-11-09): fine marks read up to 2.65 (camera
# 5k; scorpion 20k and watch 50k 2.6, low-poly 5k 2.46, mech 20k 2.37), crumpled ones from 2.95 (drill 5k; skeleton
# 5k 3.11). 2.2 took the dog's 5k (2.34) out, but put six models marked fine a rung up (the watch to 100k). One share
# of the picture can't tell a crumpled face from a panel a little off, so the margin is small.
CLOSE_OK_PCT = 2.65
# ...unless a bigger budget comes no closer than this share of the score: the triangles have stopped helping, and what
# is left is the texture's own resolution. The watch read 4.14, 3.08, 2.82, 2.70, 2.93, 2.73 at 20k to 75k, went on to
# 100k for it, and at 35k and up looked the same to the eye (2026-11-05).
CLOSE_GAIN = 0.9
# Rungs looked at under a pick made by CLOSE_GAIN, at most: each is a quick look (about a minute with a bake).
FLAT_STEPS_DOWN = 2

# Where a baked search starts: the first of GUESS_RUNGS whose quick cut stands off the original by no more than
# GUESS_MEAN_PCT on average (shape alone, no bake: about a second a rung). Against the 39 picks of the 42-model run
# (2026-11-08) it named the pick 18 times and missed by more than one rung 3 times; started there instead of the middle
# of the ladder, the search would have baked 87 rungs instead of 142. The worst spot and the shading angle guessed worse
# (31-32 within a rung). The bake and the look still decide: the guess only says where to look first.
GUESS_RUNGS = (5000, 10000, 20000, 35000, 50000, 100000)
GUESS_MEAN_PCT = 0.076


def _quick_look(in_path: Path, budget: int, texture_size: int, res: int, bake: bool, high: Path | None = None,
                close_under: float | None = None) -> dict[str, Any]:
    """A quick cut (no second pass) looked at from the six views, baked when baking is on, and up close when
    from afar no more than `close_under` of it differs: past that the rung is lost anyway."""
    from studio_bridge.game_look import close_up, compare as look

    step: dict[str, Any] = {"targetTris": budget}
    for kind in ("baked",) if bake else ("plain",):
        fd, name = tempfile.mkstemp(suffix=".glb")
        os.close(fd)
        try:
            job = {"targetTris": budget, "textureSize": texture_size, **({"forBake": True} if kind == "baked" else {})}
            if found := _hidden(in_path):
                job["dropFile"] = found["file"]
            cut = _game_mjs(in_path, Path(name), job)
            if kind == "baked":
                # At the size the model ships with: a bake at 1024 read far off what 2048 gives (statue 200k: 8.3 -> 3.4%).
                _bake(in_path, Path(name), cut["shift"], texture_size, high, quick=True)
            looked = look(in_path, Path(name), cut["shift"], res=res)
            seen = looked["noticeablePct"]
            tangles = _tangled_over(in_path, Path(name))
            if close_under is not None and seen <= close_under:
                step["closePct"] = close_up(in_path, Path(name), cut["shift"])["closePct"]
        finally:
            try:
                Path(name).unlink(missing_ok=True)
            except OSError:  # Windows: still held
                pass
        if "noticeablePct" not in step or seen < step["noticeablePct"]:
            step.update({"triangles": cut["after"]["triangles"], "noticeablePct": seen, "lightPct": looked["lightPct"],
                         "creasePct": looked["creasePct"],
                         "baked": kind == "baked", **tangles})
    return step


def _too_tangled(measured: dict[str, Any]) -> bool:
    return measured.get("tangledPct", 0) - measured.get("originalTangledPct", 0) > TANGLED_OK_PCT


def _crumpled(budget: int, looked: dict[str, Any], purpose: dict[str, Any], baked: bool) -> bool:
    """A plain cut with creases the original hasn't on more than CREASE_OK_PCT of it, or under the floor the
    eye set with shading further off than LOW_LIGHT_OK_PCT. A baked cut is judged by its look alone: the
    relief its normal map draws reads as creases (the pump baked at 10k, clean to the eye: 1.4%)."""
    if baked:
        return False
    if looked.get("creasePct", 0) > purpose.get("creaseOkPct", math.inf):
        return True
    return budget < purpose.get("lightFloor", 0) and looked["lightPct"] > purpose["lowLightPct"]


def _auto_budget(in_path: Path, texture_size: int, ok_pct: float, purpose_name: str, purpose: dict[str, Any],
                 bake: bool = False, bake_ok_pct: float | None = None) -> dict[str, Any]:
    """The smallest budget whose cut looks like the original (noticeablePct ≤ ok_pct, or bake_ok_pct for a
    baked cut: each was marked by eye on its own), by halving the ladder: a few quick cuts (no second pass)
    looked at from the six views, a borderline one redone in full. Bigger budgets look at least as good,
    so the search can skip. Returns the pick and every budget tried, in order."""
    original = _shaded(in_path)
    faces = original[1]
    found = _hidden(in_path, original)  # once for every quick cut
    floor, ladder = (purpose["bakeFloor"], purpose["bakeLadder"]) if bake else (purpose["floor"], purpose["ladder"])
    if len(faces) <= floor:  # already light: nothing to cut
        return {"picked": len(faces), "okPct": ok_pct, "tried": []}
    ladder = [b for b in ladder if b < len(faces)] + [len(faces)]
    # Measured for the regular look only, the 384 px one.
    guess = _guess(in_path, original, found, ladder, texture_size) if bake and purpose_name != "background" else None
    original = None
    high = _unpacked(in_path) if bake else None  # unpacked once for every quick bake
    try:
        picked = _search(in_path, texture_size, ok_pct, purpose_name, purpose, bake, bake_ok_pct, ladder, high, guess)
        return {**picked, **({"guessTris": ladder[guess]} if guess is not None else {})}
    finally:
        if high is not None and high != in_path:
            try:
                high.unlink(missing_ok=True)
            except OSError:
                pass


def _guess(in_path: Path, original, found, ladder: list[int], texture_size: int) -> int | None:
    """The rung of `ladder` the search looks at first (GUESS_MEAN_PCT): up GUESS_RUNGS until a quick cut stands off
    the original little enough on average, the last of them looked at when none does."""
    reference = _Reference(_visible(original, found))
    at = None
    for budget in (b for b in GUESS_RUNGS if b in ladder[:-1]):
        fd, name = tempfile.mkstemp(suffix=".glb")
        os.close(fd)
        try:
            job = {"targetTris": budget, "textureSize": texture_size, "forBake": True, **({"dropFile": found["file"]} if found else {})}
            cut = _game_mjs(in_path, Path(name), job)
            off = reference.compare(Path(name), cut["shift"])[0]["meanPct"]
        finally:
            try:
                Path(name).unlink(missing_ok=True)
            except OSError:
                pass
        at = ladder.index(budget)
        if off <= GUESS_MEAN_PCT:
            break
    return at


def _search(in_path: Path, texture_size: int, ok_pct: float, purpose_name: str, purpose: dict[str, Any],
            bake: bool, bake_ok_pct: float | None, ladder: list[int], high: Path | None, guess: int | None = None) -> dict[str, Any]:
    tried: list[dict[str, Any]] = []
    only_close_off: list[dict[str, Any]] = []  # right from afar, off up close
    lo, hi = 0, len(ladder) - 1  # ladder[hi] is the whole model: it always passes
    # Most models pass at the floor the eye set, and one whose shading is off there can't go under it (fewer
    # triangles only shade worse), so that rung is looked at first: one look settles the dog, the snowman,
    # the knights; the camera needs three, as before.
    floor = ladder.index(purpose["lightFloor"]) if not bake and purpose.get("lightFloor") in ladder[:-1] else None
    first = floor
    # Up close is part of the search: climbing a rung at a time after it, each with a full bake, took the watch 10 bakes.
    close_under = bake_ok_pct * RECHECK_MARGIN if bake and bake_ok_pct and purpose_name != "background" else None

    def look(mid: int) -> tuple[dict[str, Any], bool, bool]:
        """One rung looked at: (what was measured, right from afar, off up close). Raises RuntimeError when it
        couldn't be cut or baked, after it was added to `tried`."""
        try:
            try:
                step = _quick_look(in_path, ladder[mid], texture_size, purpose["res"], bake, high, close_under)
            except _BakeTooLong:
                raise
            except RuntimeError:  # once more: a passing failure must not make the model heavier
                step = _quick_look(in_path, ladder[mid], texture_size, purpose["res"], bake, high, close_under)
        except RuntimeError as exc:  # this budget couldn't be baked: a bigger one still may, and the report says so
            tried.append({"targetTris": ladder[mid], "failed": str(exc)[:160]})
            raise
        seen = step["noticeablePct"]
        limit = bake_ok_pct if step.get("baked") and bake_ok_pct else ok_pct
        if limit < seen <= limit * RECHECK_MARGIN:
            fd, name = tempfile.mkstemp(suffix=".glb")
            os.close(fd)
            full: dict[str, Any] = {}
            try:
                full = _best_of(in_path, Path(name), {"targetTris": ladder[mid], "textureSize": texture_size, "purpose": purpose_name, "bake": bake})
            finally:
                for extra in [name, *(full.get("extraFiles") or {}).values()]:
                    try:
                        Path(extra).unlink(missing_ok=True)
                    except OSError:
                        pass
            seen = step["fullNoticeablePct"] = full["after"]["look"]["noticeablePct"]
            limit = bake_ok_pct if full["after"].get("bake", {}).get("used") and bake_ok_pct else ok_pct
            step.update({k: full["after"][k] for k in ("tangledPct", "originalTangledPct") if k in full["after"]})
            step.update({k: full["after"]["look"][k] for k in ("lightPct", "creasePct")})
        tried.append(step)
        # Off up close never goes as far as the whole model, ladder[-1]: at the top rung the report says so.
        close_off = step.get("closePct", 0) > CLOSE_OK_PCT and mid < len(ladder) - 2
        fine_afar = seen <= limit and not _too_tangled(step) and not _crumpled(ladder[mid], step, purpose, step.get("baked", False))
        if fine_afar and close_off:
            only_close_off.append(step)
        return step, fine_afar, close_off

    # A guessed start (_guess) is looked at first and, when right, the rung under it: a right guess takes two looks. When
    # not, halving goes on above it as before: the rung over a wrong guess cost the statue and the harbor a look more
    # (guessed 50k, picked 100k and 75k), as the guess runs low on heavy ones.
    first = guess if guess is not None else first
    while lo < hi:
        mid, first = (first, None) if first is not None and lo <= first < hi else ((lo + hi) // 2, None)
        try:
            step, fine_afar, close_off = look(mid)
        except RuntimeError as exc:
            lo = hi if isinstance(exc, _BakeTooLong) else mid + 1
            continue
        if fine_afar and not close_off:
            hi = mid
            if floor is not None and mid >= floor and step["lightPct"] > purpose["lowLightPct"]:
                lo = max(lo, floor)
        else:
            lo = mid + 1
        if mid == guess and hi == mid:
            first = mid - 1
    picked, flat = ladder[lo], None
    measured = {s["targetTris"]: s["closePct"] for s in tried if "closePct" in s}

    def flat_at(budget: int, close: float) -> bool:
        """More triangles have stopped helping: some bigger budget was looked at up close, and none of them came
        closer than CLOSE_GAIN of this one. Against every bigger one, not the next only: compared rung by rung, the
        lattice crept down 100k -> 75k -> 60k, each step under 10 % off and 12 % off in all (2026-11-07)."""
        above = [measured[b] for b in measured if b > budget]
        return bool(above) and min(above) >= close * CLOSE_GAIN

    for step in sorted(only_close_off, key=lambda s: s["targetTris"]):
        if step["targetTris"] < picked and flat_at(step["targetTris"], step["closePct"]):
            picked, flat = step["targetTris"], step["closePct"]
            break
    # The same rule looked at from below. The halving starts in the middle of the ladder and goes up while a rung is off
    # up close, so a pick made by it has never seen the rungs under it: dragon, Pixal3D knight and armor got 50k, with
    # 50k to 200k all within 2 % of each other, and 35k or 42k never looked at (exam 4). So a rung at a time down, while
    # the one under is right from afar and flat_at holds for it; FLAT_STEPS_DOWN looks at most, each a quick look like
    # the search's own.
    at = ladder.index(picked)
    for _ in range(FLAT_STEPS_DOWN if flat is not None else 0):
        if at == 0:
            break
        known = next((s for s in tried if s["targetTris"] == ladder[at - 1]), None)
        if known is not None:
            step, fine_afar = known, known in only_close_off
        else:
            try:
                step, fine_afar, _ = look(at - 1)
            except RuntimeError:
                break
        if not fine_afar or "closePct" not in step or not flat_at(ladder[at - 1], step["closePct"]):
            break
        at -= 1
        picked, flat = ladder[at], step["closePct"]
        measured[picked] = step["closePct"]
    return {"picked": picked, "okPct": ok_pct, **({"bakeOkPct": bake_ok_pct} if bake else {}), **({"closeFlatPct": flat} if flat is not None else {}), "tried": tried}


# A model this light is cut both ways, plain and baked, and the closer kept: it takes seconds, and on
# tiny ones baking can lose (RiggedFigure, 256 triangles cut to 128: 27% noticeable plain, 40% baked).
BOTH_UNDER_TRIS = 100_000


def _geometry_skip(path: Path, params: dict, multi=None) -> str | None:
    budget, size = params.get("targetTris", 20000), params.get("textureSize", 2048)
    if params.get("bake") is not True:
        return "bake_disabled"
    if type(budget) is not int or not 500 <= budget <= 200_000:
        return "triangle_budget"
    if type(size) is not int or size not in (512, 1024, 2048, 4096):
        return "texture_size"
    for key in ("autoBudget", "height", "maxErrorPct", "regularize", "lods", "impostor", "godot", "moving"):
        if params.get(key):
            return key
    meta = _glb_json(path)
    if meta.get("skins"):
        return "skin"
    if meta.get("animations"):
        return "animation"
    from studio_bridge import game_multi
    if meta.get("meshes") and game_multi.multiple(meta):
        parts = game_multi.plan(meta, budget)
        if isinstance(parts, str):
            return parts
        if multi is not None:
            multi.extend(parts)
        return None
    if len(meta.get("meshes", [])) != 1:
        return "mesh_count"
    prims = meta["meshes"][0]["primitives"]
    nodes = [n for n in meta.get("nodes", []) if "mesh" in n]
    if len(prims) != 1:
        return "primitive_count"
    if len(nodes) != 1:
        return "mesh_node_count"
    prim = prims[0]
    if "skin" in nodes[0] or "JOINTS_0" in prim["attributes"]:
        return "skin"
    if prim.get("targets"):
        return "morph_targets"
    if len(meta.get("scenes", [])) != 1:
        return "scene_count"
    if any("matrix" in n or min(n.get("scale", [1])) <= 0 for n in meta["nodes"]):
        return "matrix_or_nonpositive_scale"
    pos = meta["accessors"][prim["attributes"]["POSITION"]]
    if pos["componentType"] != 5126 or "min" not in pos or "max" not in pos:
        return "position_format"
    if sum(max(abs(a), abs(b))**2 for a, b in zip(pos["min"], pos["max"])) > 4:
        return "coordinate_domain"
    if "material" not in prim:
        return "no_material"
    mat = meta["materials"][prim["material"]]
    alpha = mat.get("alphaMode", "OPAQUE")
    if alpha not in ("OPAQUE", "BLEND", "MASK"):
        return "alpha_invalid"
    constant = _constant_pbr(prim, mat)
    if not constant and "TEXCOORD_0" not in prim["attributes"]:
        return "missing_uv0"
    if not constant and alpha == "OPAQUE" and not _has_colour(meta):
        return "no_colour"
    if reason := _blender_bakes(meta, False):
        # Extension names from the upload are not telemetry labels.
        return reason if reason in ("strips, fans, lines or points", "instances", "a texture format",
                                    "a second set of UVs or a texture transform") else "material_extension"
    base = mat.get("pbrMetallicRoughness", {}).get("baseColorTexture")
    glow = mat.get("emissiveTexture")
    for slot in (base, glow):
        if slot is not None and (not isinstance(slot, dict) or type(slot.get("index")) is not int
                                 or not 0 <= slot["index"] < len(meta.get("textures", []))):
            return "texture_index"
    if not constant and alpha == "OPAQUE" and base is None and not (glow is not None and any(mat.get("emissiveFactor", []))):
        return "no_active_colour_map"
    return None


def _geometry_enabled(path: Path, params: dict, multi=None) -> bool:
    if os.getenv("PW_GAME_GEOMETRY") != "1":
        return False
    if reason := _geometry_skip(path, params, multi):
        monitor.stage("legacy", admission="fallback", reason=reason, route="legacy")
        return False
    return True


def _best_of(in_path: Path, out_path: Path, params: dict[str, Any], *, allow_geometry=False) -> dict[str, Any]:
    """With bake: the cut by shape alone, baked. Made side by side with the plain cut at first, the baked
    one was closer to the original at every budget on all six bench models once its UVs were packed
    tightly (16 of 16: camera 5k 3.44 -> 1.13%, drill 20k 0.45 -> 0.28%, mech 20k 12.98 -> 2.41%), so on
    a heavy model the plain one is made only when baking can't be done or fails; a light one gets both."""
    plain = {k: v for k, v in params.items() if k not in ("bake", "forBake")}
    if not params.get("bake"):
        return _game_prep(in_path, out_path, plain)
    triangles = _triangles_in_file(in_path)
    parts = []
    geometry = allow_geometry and _geometry_enabled(in_path, params, parts)
    if geometry and parts:
        from studio_bridge import game_multi
        outcome = game_multi.run(in_path, out_path, params, parts)
        if isinstance(outcome, dict):
            return outcome
        monitor.stage("legacy", admission="fallback", reason=outcome, route="legacy")
        geometry = False
    if geometry and triangles <= params.get("targetTris", 20000):
        monitor.stage("legacy", admission="fallback", reason="already_within_budget", route="legacy")
        geometry = False
    if geometry:
        monitor.stage("setup", admission="passed")
        if not _geometry_blender():
            monitor.stage("uv", failure="blender_unavailable")
            raise RuntimeError("geometry requires Blender")
    why_not = ("no Blender here" if not geometry and not _blender()
               else "nothing was cut" if triangles <= int(params.get("targetTris") or 20000)
               else None)
    if not why_not:
        fd, name = tempfile.mkstemp(suffix=".glb")
        os.close(fd)
        baked_path = Path(name)
        try:
            baked = _game_prep(in_path, baked_path, {**plain, "forBake": True}, geometry=geometry)
            if not geometry and triangles <= BOTH_UNDER_TRIS:
                first = _game_prep(in_path, out_path, plain)
                seen = [r["after"].get("look", {}).get("noticeablePct", math.inf) for r in (first, baked)]
                # Alike to the eye (CesiumMan at 2000 judged at 128 px: 0% both), the one that bends better.
                bend = [(r["after"].get("moving") or {}).get("bendPct", 0) for r in (first, baked)]
                if (seen[0], bend[0]) <= (seen[1], bend[1]):
                    for extra in (baked.get("extraFiles") or {}).values():
                        Path(extra).unlink(missing_ok=True)
                    first["after"]["bake"] = {"used": False, "noticeablePct": {"plain": seen[0], "baked": seen[1]}}
                    first["steps"].append(f"kept the plain cut: it looks closer to the original ({seen[0]:g}% of the picture differs, baked {seen[1]:g}%)")
                    return first
                for extra in (first.get("extraFiles") or {}).values():
                    Path(extra).unlink(missing_ok=True)
                baked["after"]["bake"] = {"used": True, "noticeablePct": {"plain": seen[0], "baked": seen[1]}}
            else:
                baked["after"]["bake"] = {"used": True}
            shutil.copyfile(baked_path, out_path)
            return baked
        except RuntimeError as exc:
            if geometry:
                raise
            why_not = str(exc)[:160]
        finally:
            try:
                baked_path.unlink(missing_ok=True)
            except OSError:  # Windows: trimesh may still hold it
                pass
    report = _game_prep(in_path, out_path, plain)
    report["after"]["bake"] = {"used": False, "why": why_not}
    report["steps"].append(f"baking skipped: {why_not}")
    return report


def game_prep(in_path: Path, out_path: Path, params: dict[str, Any]) -> dict[str, Any]:
    """With autoBudget, first the smallest budget that doesn't look noticeably different, then the cut.
    With bake, each cut is also made baked, and the one that looks closer is kept.
    With collision, convex pieces for game physics are made from the original alongside (game_collision).
    With impostor, the finished model is pictured for the farthest view (game_impostor)."""
    collision = None
    # A broken model is mended first, and everything after (hidden faces, cuts, bakes, look check, collision,
    # LODs) works on the mended one: the search for hidden faces tells the outside by the front of a face, and
    # a face turned inwards would read as hidden and be left out, a hole where it was.
    mended = _mended(in_path)
    work = mended["path"] if mended else in_path
    try:
        if params.get("collision"):
            from studio_bridge.game_collision import Collision

            collision = Collision(work)
        report = _game_prep_job(work, out_path, params)
        pieces = collision.finish(report, report.get("shift")) if collision else None
        if params.get("lods"):
            from studio_bridge.game_lod import add_lods

            add_lods(work, out_path, params, report)
        if params.get("impostor"):
            from studio_bridge.game_impostor import add_impostor

            add_impostor(out_path, report)
        if params.get("godot"):
            from studio_bridge.game_godot import add_godot

            add_godot(report, bool(params.get("lods")), pieces, bool(params.get("moving")))
        report.pop("shift", None)
        if mended:
            report["before"] = mended["before"]  # the model as uploaded, not the mended copy
            steps = report.setdefault("steps", [])
            steps[1 if steps[:1] == ["welded"] else 0 : 0] = mended["steps"]
        return report
    finally:
        if collision:
            collision.stop()
        _forget_hidden(work)  # what's hidden was worked out once for every cut of this job
        from studio_bridge.game_look import forget_close

        forget_close(work)
        if mended:
            work.unlink(missing_ok=True)


def _mended(in_path: Path) -> dict[str, Any] | None:
    """The model with what shows as holes mended (tools_node/repair.mjs: duplicate triangles dropped, T-junctions
    stitched, faces turned inwards turned back), in a file of its own with the original's stats and the report steps; None when
    nothing needed mending, so a sound model goes on as it was uploaded."""
    node = shutil.which("node")
    if not node or not (TOOLS_NODE / "repair.mjs").is_file():
        raise RuntimeError("no gltf-transform here to prepare the model")
    fd, name = tempfile.mkstemp(suffix=".glb")
    os.close(fd)
    path = Path(name)
    done = subprocess.run([node, str(TOOLS_NODE / "repair.mjs"), str(in_path), name], capture_output=True, text=True, timeout=600)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    if done.returncode == 3:  # nothing to work on: the reason is for the user
        path.unlink(missing_ok=True)
        raise ValueError(done.stderr.strip().splitlines()[-1][:300])
    if done.returncode != 0 or not lines:
        path.unlink(missing_ok=True)
        raise RuntimeError(f"could not read the model: {(done.stderr or done.stdout).strip()[-300:]}")
    result = json.loads(lines[-1])
    if not result["wrote"]:
        path.unlink(missing_ok=True)
        return None
    steps = []
    if result.get("relabelled"):
        steps.append(f"read {result['relabelled']} textures by their content: the file named the wrong image format for them (as Godot and browsers do)")
    if result.get("broken"):
        steps.append(f"removed {result['broken']} triangles with a corner at no real place (a coordinate that is NaN or infinite: glTF forbids it, nothing can draw it)")
    if result.get("normals"):
        steps.append(f"made {result['normals']} normals new from the faces around them (they pointed nowhere: NaN, infinite or zero, which an engine draws black)")
    if result.get("duplicates"):
        steps.append(f"removed {result['duplicates']} duplicate triangles (the same triangle twice: it flickers in an engine and spends the budget)")
    if result["stitched"]:
        steps.append(f"stitched {result['stitched']} T-junctions (edges that met without sharing a vertex: seen as holes, they stop the cut)")
    if result["turned"]:
        steps.append(f"turned {result['turned']} triangles that faced inwards (an engine draws only their front, so they showed as holes)")
    return {"path": path, "before": result["before"], "steps": steps}


def _game_prep_job(in_path: Path, out_path: Path, params: dict[str, Any]) -> dict[str, Any]:
    if not params.get("autoBudget"):
        if os.getenv("PW_GAME_GEOMETRY") == "1":
            monitor.stage("filter")
            if not params.get("bake"):
                monitor.stage("legacy", admission="fallback", reason="bake_disabled", route="legacy")
        return _best_of(in_path, out_path, params, allow_geometry=True)
    monitor.stage("legacy", admission="fallback", reason="autoBudget", route="legacy")
    purpose_name, purpose = _purpose(params)
    ok_pct = float(params.get("maxNoticeablePct") or purpose["okPct"])
    texture_size = int(params.get("textureSize") or 2048)
    bake = bool(params.get("bake")) and _blender() is not None
    bake_ok_pct = float(params.get("maxNoticeablePct") or purpose["bakeOkPct"])
    auto = _auto_budget(in_path, texture_size, ok_pct, purpose_name, purpose, bake=bake, bake_ok_pct=bake_ok_pct)
    plain = {k: v for k, v in params.items() if k not in ("autoBudget", "maxErrorPct", "maxNoticeablePct")}
    # No budget could be baked: every failure climbs a rung, so the search ended on the whole model, uncut. A cut
    # without a bake is lighter, and the plain ladder was marked by eye for it.
    bake_failed = [step["targetTris"] for step in auto["tried"] if "failed" in step] if auto["tried"] and all("failed" in step for step in auto["tried"]) else []
    if bake_failed:
        bake = False
        plain.pop("bake", None)
        auto = _auto_budget(in_path, texture_size, ok_pct, purpose_name, purpose)
    auto["purpose"] = purpose_name
    plain["closeCheck"] = bake and purpose_name != "background"  # a far-off prop is never seen up close
    report = _best_of(in_path, out_path, {**plain, "targetTris": auto["picked"]})
    # The look is judged standing still. A model that moves also has to bend right: while it breaks more than
    # MOVING_BEND_OK_PCT, the next rung up is cut (the whole model always passes). Not a halving search:
    # bending isn't steady in the budget (the fox broke worse at 450 triangles than at 300).
    # Likewise a cut that still shows through after its holes were mended (_game_prep): the harbor, the TRELLIS
    # bust and knight at 20k, which looked well off anyway; one whose texture went into streaks (TORN_OK_PCT);
    # and one off up close (CLOSE_OK_PCT), though that never goes as far as the whole model: past the top rung
    # the report says so.
    looked = auto["picked"]
    whole = _triangles_in_file(in_path)
    ladder = purpose["bakeLadder" if bake else "ladder"]

    def flaws(after):
        found = {}
        if (after.get("moving") or {}).get("bendPct", 0) > MOVING_BEND_OK_PCT:
            found["bendPct"] = after["moving"]["bendPct"]
        if (after.get("seeThrough") or {}).get("seeThroughPatchPx", 0) >= SEE_THROUGH_HOLE_PX:
            found["seeThroughPatchPx"] = after["seeThrough"]["seeThroughPatchPx"]
        if (after.get("torn") or {}).get("tornPct", 0) > TORN_OK_PCT:
            found["tornPct"] = after["torn"]["tornPct"]
        close = (after.get("closeUp") or {}).get("closePct", 0)
        if close > CLOSE_OK_PCT and any(auto["picked"] < b < whole for b in ladder):
            # Not when more triangles have stopped bringing it closer: found in the search, or on the way up here.
            before = next((b["closePct"] for b in reversed(bent) if "closePct" in b), None)
            if "closeFlatPct" not in auto and (before is None or close < before * CLOSE_GAIN):
                found["closePct"] = close
            else:
                auto.setdefault("closeFlatPct", close)
        return found

    bent: list[dict[str, Any]] = []
    while (found := flaws(report["after"])) and auto["picked"] < whole:
        bent.append({"targetTris": auto["picked"], **found})
        for extra in (report.get("extraFiles") or {}).values():
            Path(extra).unlink(missing_ok=True)
        auto["picked"] = next((b for b in ladder if auto["picked"] < b < whole), whole)
        report = _best_of(in_path, out_path, {**plain, "targetTris": auto["picked"]})
    if bent:
        auto["bentAt"] = bent
    why = [f"broke {bent[0]['bendPct']:g}% where it bends" if "bendPct" in bent[0] else "",
           f"showed through ({bent[0]['seeThroughPatchPx']} pixels)" if "seeThroughPatchPx" in bent[0] else "",
           f"had its texture in streaks ({bent[0]['tornPct']:g}%)" if "tornPct" in bent[0] else "",
           f"was off up close ({bent[0]['closePct']:g}%)" if "closePct" in bent[0] else ""] if bent else []
    report["after"]["autoBudget"] = auto
    report["steps"].insert(1, f"budget picked: {auto['picked']} triangles, the fewest that don't look noticeably different"
                           + (f", bend right, don't show through and keep their texture whole ({looked} looked right but "
                              f"{' and '.join(w for w in why if w)})" if bent else ""))
    if (report["after"].get("closeUp") or {}).get("closePct", 0) > CLOSE_OK_PCT:
        report["steps"].append(f"still off up close ({report['after']['closeUp']['closePct']:g}% of the picture at its finest details): "
                               + ("more triangles stopped bringing it closer" if "closeFlatPct" in auto else "this is the top budget"))
    if bake_failed:
        report["steps"].append(f"couldn't be baked at {', '.join(map(str, bake_failed))} triangles: cut without baking")
    elif failed := [step["targetTris"] for step in auto["tried"] if "failed" in step]:
        report["steps"].append(f"couldn't be baked at {', '.join(map(str, failed))} triangles: those budgets were passed over")
    return report


def _game_prep(in_path: Path, out_path: Path, params: dict[str, Any], *, geometry=False) -> dict[str, Any]:
    # trimesh would flatten the model into one mesh and drop its textures; a game needs both,
    # so the whole job runs in gltf-transform, which also unpacks Draco / meshopt on the way in.
    # trimesh only reads both files afterwards, to measure how much the shape and shading changed.
    import numpy as np

    job: dict[str, Any] = {
        "targetTris": int(params.get("targetTris") or 20000),
        "textureSize": int(params.get("textureSize") or 2048),
    }
    if params.get("maxErrorPct"):
        job["maxErrorPct"] = float(params["maxErrorPct"])
    if params.get("forBake"):
        job["forBake"] = True
        if geometry:
            job["geometry"] = True
    if params.get("regularize") in ("light", "full"):
        job["regularize"] = params["regularize"]
    # What no one sees is found first: the cut leaves it out, and the cut is measured against the rest.
    # Then the cut runs in node while this process gets the original ready to measure against; a huge
    # model is done one after the other, so the two copies of it don't sit in memory at once.
    from concurrent.futures import ThreadPoolExecutor

    original = _shaded(in_path)
    found = _hidden(in_path, original, native_visibility=geometry)
    if found:
        job["dropFile"] = found["file"]
    if _triangles_in_file(in_path) > OVERLAP_MAX_TRIS:
        original = None
        result = _game_mjs(in_path, out_path, job)
        original = _visible(_shaded(in_path), found)
        reference = _Reference(original)
    else:
        original = _visible(original, found)
        with ThreadPoolExecutor(max_workers=1) as pool:
            cutting = pool.submit(_game_mjs, in_path, out_path, job)
            reference = _Reference(original)
            result = cutting.result()
    if geometry:
        if not result.get("geometry") or not result["budgetReached"]:
            raise RuntimeError("geometry not applied or over budget")
        monitor.stage("deviation")
    to_budget = "maxErrorPct" not in job and not geometry
    deviation, lost = reference.compare(out_path, result["shift"], find_lost=to_budget)
    steps = list(result["steps"])

    # To a budget a whole part can go (the error limit is off): find what went missing, keep a vertex
    # there, cut again, all in this one run. A round stays only if the shape came closer: the worst
    # spot smaller or the whole closer, and the whole no more than 5% further off than the first cut.
    # Worst spots by the exact lostMaxPct (missing or standing off past the bake's reach), so a round is kept or not for what it changed. A round closer
    # one way and further the other (the whole closer, its worst spot further) is kept if it looks closer.
    first_mean, kept, tried, looked = deviation["meanPct"], [], 0, {}
    while lost is not None and tried < KEEP_ROUNDS and (lost > KEEP_LOST_PCT).any():
        more = _lost_detail(original, lost, job["targetTris"], kept)
        if not more:
            break
        tried += 1
        fd, keep_name = tempfile.mkstemp(suffix=".f32")
        os.close(fd)
        fd, second_name = tempfile.mkstemp(suffix=".glb")
        os.close(fd)
        keep_path, second_path = Path(keep_name), Path(second_name)
        try:
            keep_path.write_bytes(_keep_file(original, kept + more))
            second = _game_mjs(in_path, second_path, {**job, "keepFile": str(keep_path)})
            again, again_lost = reference.compare(second_path, second["shift"], find_lost=True)
            closer = (again["lostMaxPct"] < 0.97 * deviation["lostMaxPct"] or again["meanPct"] < 0.97 * deviation["meanPct"]
                      or again["offPct"] < 0.97 * deviation["offPct"])
            plainly = (again["lostMaxPct"] <= deviation["lostMaxPct"] and again["meanPct"] <= deviation["meanPct"]
                       and again["offPct"] <= deviation["offPct"])
            if closer and again["meanPct"] <= 1.05 * first_mean and (
                plainly or _looks_closer(in_path, (second_path, second["shift"]), (out_path, result["shift"]), looked)
            ):
                shutil.copyfile(second_path, out_path)
                kept += more
                result, deviation, lost = second, again, again_lost
                looked.pop(str(out_path), None)  # out_path holds another cut now
            else:
                break
        finally:
            keep_path.unlink(missing_ok=True)
            try:
                second_path.unlink(missing_ok=True)
            except OSError:  # Windows: trimesh may still hold it
                pass
    steps = list(result["steps"])
    if kept:
        steps.append(f"lost details found and kept: {len(kept)} spots in {tried} rounds, worst spot now {deviation['maxPct']:g}% off")

    # The same for a model that moves, over the frames of its clips: where a cut breaks as it bends (a knee,
    # an elbow), keep vertices there too. Rounds as above, the frames deciding, the shape at rest no more
    # than MOVING_REST_SLACK further off on the whole.
    moving = None
    if to_budget and _animated(in_path):
        moves = _Moves(in_path)
        moving, moving_lost = moves.compare(out_path)
        rest_keep = (original[0] if original[3] is None else original[3])[kept] if kept else np.zeros((0, 3))
        # Each round adds points where the last cut tried broke worst, kept or not: a round can mend the
        # frames on the whole yet open a new worst spot (the plain fox at 300: mean 0.428 -> 0.366%, worst
        # 3.06 -> 3.73%), and the next one mends that. A cut is taken only if better than the best so far.
        kept_moving, trying, trial_lost, tried_moving = [], [], moving_lost, 0
        while tried_moving < KEEP_ROUNDS and (trial_lost > KEEP_LOST_PCT).any():
            more = _lost_detail((moves.rest,), trial_lost, job["targetTris"], trying)
            if not more:
                break
            tried_moving += 1
            trying = trying + more
            fd, keep_name = tempfile.mkstemp(suffix=".f32")
            os.close(fd)
            fd, second_name = tempfile.mkstemp(suffix=".glb")
            os.close(fd)
            keep_path, second_path = Path(keep_name), Path(second_name)
            try:
                points = np.vstack([rest_keep, moves.raw[trying]])
                keep_path.write_bytes(np.asarray(points, dtype=np.float32).tobytes())
                second = _game_mjs(in_path, second_path, {**job, "keepFile": str(keep_path)})
                again_moving, trial_lost = moves.compare(second_path)
                again, _ = reference.compare(second_path, second["shift"])
                closer = again_moving["maxPct"] < 0.97 * moving["maxPct"] or again_moving["meanPct"] < 0.97 * moving["meanPct"]
                rest_ok = again["meanPct"] <= max(MOVING_REST_SLACK * first_mean, first_mean + MOVING_REST_EPS_PCT)
                if closer and again_moving["maxPct"] <= moving["maxPct"] and rest_ok:
                    shutil.copyfile(second_path, out_path)
                    kept_moving = trying
                    result, deviation, moving = second, again, again_moving
                    steps = list(result["steps"])
            finally:
                keep_path.unlink(missing_ok=True)
                try:
                    second_path.unlink(missing_ok=True)
                except OSError:  # Windows: trimesh may still hold it
                    pass
        if kept_moving:
            if kept:  # the steps came back with the new cut
                steps.append(f"lost details found and kept: {len(kept)} spots, worst spot now {deviation['maxPct']:g}% off")
            steps.append(f"breaks in motion found and kept: {len(kept_moving)} spots in {tried_moving} rounds, worst frame now {moving['maxPct']:g}% off")
        if moving["bendPct"] > MOVING_BEND_OK_PCT and not params.get("maxErrorPct"):
            steps.append(f"still breaks where it bends ({moving['bendPct']:g}% of its size further off moving than at rest): "
                         "the auto budget gives a moving model the triangles it needs")

    # Left out what is hidden, the cut is looked at all round as a viewer draws it (back faces not drawn).
    # Where a patch of it shows through, what was left out around there comes back (HIDDEN_RINGS_AT_HOLES
    # rings around the faces drawn at the holes) and the budget grows by those faces' share of what shows,
    # so the rest is cut as finely as before; up to SEE_THROUGH_MENDS times, a try kept only if its biggest
    # patch is smaller. Two kinds of hole close this way: a slit into what was left out, and the edge of
    # what was kept folding over where a cut met it (the dog: 37 pixels, none of them onto anything left
    # out). Brought back without the extra triangles, those faces took budget from what shows (dragon
    # 17.26 -> 17.7%, chest 2.09 -> 2.38%); a layer put back behind, cut on its own, closed slits but not
    # folds (the dog stayed at 24-29 pixels); a margin grown everywhere cost the Direct3D-S2 knight 1.06 ->
    # 6.29% for a 7-pixel patch. Scattered single pixels are an edge grazed, not a hole.
    see = None
    if found:
        from studio_bridge.game_look import see_through

        holes = first = see_through(in_path, out_path, result["shift"])
        also: tuple[int, ...] = ()
        for _ in range(0 if geometry else SEE_THROUGH_MENDS):
            more = set(holes["originalFaces"]) - set(also)
            if holes["seeThroughPatchPx"] < SEE_THROUGH_HOLE_PX or not more:
                break
            trying = tuple(sorted(set(also) | more))
            wider = _hidden(in_path, also=trying)
            back = found["faces"] - (wider["faces"] if wider else 0)
            extra = round(job["targetTris"] * back / max(len(found["stays"]) - found["faces"], 1))
            fd, keep_name = tempfile.mkstemp(suffix=".f32")
            os.close(fd)
            fd, second_name = tempfile.mkstemp(suffix=".glb")
            os.close(fd)
            keep_path, second_path = Path(keep_name), Path(second_name)
            try:
                keep_path.write_bytes(_keep_file(original, kept))
                mend = {**job, "targetTris": job["targetTris"] + extra, **({"dropFile": wider["file"]} if wider else {"dropFile": None})}
                mend = {k: v for k, v in mend.items() if v is not None}
                second = _game_mjs(in_path, second_path, {**mend, **({"keepFile": str(keep_path)} if kept else {})})
                again = see_through(in_path, second_path, second["shift"])
                if again["seeThroughPatchPx"] >= holes["seeThroughPatchPx"]:
                    break
                shutil.copyfile(second_path, out_path)
                result, holes, also = second, again, trying
            finally:
                for path in (keep_path, second_path):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:  # Windows: trimesh may still hold it
                        pass
        if also:
            steps = list(result["steps"])
            if kept:
                steps.append(f"lost details found and kept: {len(kept)} spots, worst spot now {deviation['maxPct']:g}% off")
            steps.append(f"showed through where hidden faces were left out (a {first['seeThroughPatchPx']}-pixel patch in 26 views): "
                         f"kept what was hidden around there, with triangles for it; now {holes['seeThroughPatchPx']}")
            deviation, _ = reference.compare(out_path, result["shift"])
        see = {k: v for k, v in holes.items() if k != "originalFaces"}

    # The shape measuring is done: its copy of the original goes before the bake and the look load their own, or a huge
    # model sits in memory twice (sphere_5M: 5.2 GB held through the bake, its peak 11 GB, 2026-12-08).
    import gc

    reference = original = lost = None  # noqa: F841
    gc.collect()

    height = None
    if job.get("forBake"):
        baked = _bake(in_path, out_path, result["shift"], job["textureSize"], fill=bool(params.get("fill")),
                      geometry=result.get("geometry"), height=bool(params.get("height")), far=max(deviation["maxPct"], deviation.get("lostMaxPct") or 0) / 100)
        height = baked.get("height")
        if params.get("height"):
            steps.append(f"height map baked for parallax: grooves of the original down to {height['depthMm']:g} mm under the light surface "
                         "(white the surface, black the deepest; an engine's parallax reads it, glTF has no place for it, so it comes as height.png)"
                         if height else "no height map: nothing of the original lies under the light surface")
        ao = ", ambient occlusion" if baked.get("ao") else ""
        steps.append(f"normal map{ao} baked from the original onto new UVs, the model's own colours kept ({baked['seconds']:g} s)" if baked.get("normalOnly")
                     else f"textures baked from the original onto new UVs: colour, roughness, metalness, normal map"
                          f"{', glow' if baked.get('glow') or 'emissive' in baked.get('passes', {}) else ''}{ao} ({baked['seconds']:g} s)")
        missed = baked.get("missedTexels") or [0, 0]
        if missed[0]:
            steps.append(f"bake rays missed {missed[0]} texels: those baked again with longer rays, {missed[1]} still met nothing")
        if baked.get("diagonalsTurned") or baked.get("stepsSmoothed"):
            steps.append(f"before baking: {baked.get('diagonalsTurned', 0)} diagonals turned to lie on the original better, "
                         f"{baked.get('stepsSmoothed', 0)} corners moved off sharp steps the original hasn't got")
        final = _glb_json(out_path)
        result["after"] = {**result["after"], "textures": len(final.get("textures", [])), "textureMaxPx": baked["size"], "fileMb": round(out_path.stat().st_size / 1048576, 2)}
        if geometry:
            # The intermediate primitive had no textures or material, and graft split its UV seams.
            attributes = final["meshes"][0]["primitives"][0]["attributes"]
            vertices = final["accessors"][attributes["POSITION"]]["count"]
            if ("TEXCOORD_0" not in attributes or final["accessors"][attributes["TEXCOORD_0"]]["count"] != vertices
                    or not final.get("materials") or not final.get("images")):
                raise RuntimeError("incomplete baked geometry")
            image_bytes = sum(final["bufferViews"][im["bufferView"]]["byteLength"] for im in final["images"])
            result["after"].update(vertices=vertices, materials=len(final["materials"]), textureMb=round(image_bytes / 1048576, 2))
        if baked.get("vertexCacheMisses") and result["after"].get("vertexCache"):  # the bake's seams, ordered again
            result["after"]["vertexCache"] = {**result["after"]["vertexCache"], "after": baked["vertexCacheMisses"]}

    after = {
        **result["after"],
        **({"geometry": result["geometry"]} if geometry else {}),
        "targetTris": job["targetTris"],
        "budgetReached": result["budgetReached"],
        "deviation": deviation,
        **({"moving": moving} if moving else {}),
        **({"hiddenLeftOut": found["faces"], "seeThrough": see} if found else {}),
    }
    if "maxErrorPct" in job:
        after["maxErrorPct"] = job["maxErrorPct"]
    if result["specks"]["pieces"]:
        after["specksRemoved"] = result["specks"]
    # "shift": where the cut was moved to, for the LOD levels (game_lod); game_prep takes it out of the report.
    report: dict[str, Any] = {"operation": "game_prep", "steps": steps, "before": result["before"], "after": after, "shift": result["shift"]}
    if height:
        report["extraFiles"] = {**(report.get("extraFiles") or {}), "height.png": height.pop("path")}
        after["height"] = height

    _game_preview(in_path, out_path, params, report, job.get("forBake"))
    try:
        if params.get("closeCheck") and job.get("forBake"):
            from studio_bridge.game_look import close_up

            after["closeUp"] = close_up(in_path, out_path, result["shift"])
    except Exception as exc:  # as above
        steps.append(f"not looked at up close: {str(exc)[:120]}")
    try:
        from studio_bridge.game_look import torn

        if result.get("seamsLoosened") and (stretched := torn(in_path, out_path, result["shift"])) is not None:
            after["torn"] = stretched
            if stretched["tornPct"] > TORN_OK_PCT and not params.get("maxErrorPct"):
                steps.append(f"texture stretched into streaks on {stretched['tornPct']:g}% of the surface (pieces of the texture "
                             "sewn together to reach the budget): baking or more triangles keep it whole")
    except Exception as exc:  # as above
        steps.append(f"texture streaks not measured: {str(exc)[:120]}")
    try:
        after.update(_tangled_over(in_path, out_path))
        if _too_tangled(after) and not params.get("maxErrorPct"):
            steps.append(f"pierces itself in {after['tangledPct']:g}% of its triangles, the original in {after['originalTangledPct']:g}%: "
                         "spikes and dents up close; the auto budget picks more triangles")
    except Exception as exc:  # as above
        steps.append(f"spikes not measured: {str(exc)[:120]}")
    return report


def _game_preview(in_path, out_path, params, report, baking):
    after, steps = report["after"], report["steps"]
    # How it looks next to the original from six fixed views, and the picture of it for the page.
    from studio_bridge.game_look import compare as look

    fd, preview_name = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        purpose_name, purpose = _purpose(params)
        after["look"] = {**look(in_path, out_path, report["shift"], Path(preview_name), res=int(params.get("lookRes") or purpose["res"])), "purpose": purpose_name}
        report["extraFiles"] = {**(report.get("extraFiles") or {}), "preview.png": preview_name}
        if not params.get("maxErrorPct"):
            if after["look"]["noticeablePct"] > purpose["bakeOkPct" if baking else "okPct"]:
                steps.append(
                    f"looks noticeably different from the original ({after['look']['noticeablePct']:g}% of the picture): "
                    "the auto budget picks the fewest triangles that don't"
                )
            # The asked budget, not the count: a 20k cut can land a few triangles short of 20000.
            elif _crumpled(after["targetTris"], after["look"], purpose, bool(baking)):
                steps.append(f"looks crumpled: creases the original hasn't on {after['look']['creasePct']:g}% of it, light "
                             f"{after['look']['lightPct']:g}% off; baking or more triangles smooth it")
            elif after["targetTris"] < (floor := purpose["bakeFloor" if baking else "floor"]) < report["before"]["triangles"]:
                steps.append(f"under {floor // 1000}k triangles detailed models tend to look crumpled at this size")
    except Exception as exc:  # a report extra: never worth failing the tool for
        Path(preview_name).unlink(missing_ok=True)
        steps.append(f"look not measured: {str(exc)[:120]}")


TOOLS_RIG = Path(__file__).resolve().parents[1] / "tools_rig"
RIG_TYPES = ("creature", "human")
MAX_RIG_TRIES = 3


def _run_tree(cmd, cwd, timeout, env):
    """subprocess.run, but a timeout stops the whole process tree: autorig.py starts its own Blender server, and a
    server left behind would hold the port and stop the next job (autorig.py refuses a server it did not start)."""
    # For an isolated native attempt keep all descendants in the supervised
    # group. The parent kills that group even if the Python child segfaults.
    if os.name == "posix" and os.getenv(monitor.TRACE) and os.getenv("PW_GAME_GEOMETRY") == "1":
        try:
            return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            monitor.failure("timeout")
            raise
    posix = os.name == "posix"
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=posix,
                            creationflags=0 if posix else subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def auto_rig(in_path: Path, out_path: Path, params: dict[str, Any]) -> dict[str, Any]:
    """A skeleton and skin weights for any creature (SkinTokens, MIT), like Mixamo / AccuRIG but not only people.
    Needs the rig worker (GPU, Dockerfile.rig) or this PC's SkinTokens install: SKINTOKENS_DIR (its folder, the cwd)
    and RIG_PYTHON (its Python). params: rigType "creature" (own skeleton, the default) or "human" (standard bone
    names, so ready-made humanoid animations play); tries 1-3 (best by the bend test); cape true (human rigs, off by
    default): loose cloth (a cape, robe, long skirt) gets swinging bone chains from the hips. The model keeps its mesh and
    materials; game_prep on the result keeps the skin (its cut keeps original points with their weights)."""
    rig_type = str(params.get("rigType") or "creature").lower()
    if rig_type not in RIG_TYPES:
        raise ValueError(f"rigType must be one of {', '.join(RIG_TYPES)}")
    tries = int(params.get("tries") or 1)
    if not 1 <= tries <= MAX_RIG_TRIES:
        raise ValueError(f"tries must be 1 to {MAX_RIG_TRIES}")
    cape = params.get("cape", False)
    if not isinstance(cape, bool):
        raise ValueError("cape must be true or false")
    folder, python = os.getenv("SKINTOKENS_DIR", ""), os.getenv("RIG_PYTHON", "")
    if not (folder and python and Path(folder, "demo.py").is_file()):
        raise RuntimeError("auto_rig runs on the rig worker (SKINTOKENS_DIR and RIG_PYTHON are not set here)")
    plain = _unpacked(in_path)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "model.glb"
            shutil.copyfile(plain, src)
            done = _run_tree(
                [python, str(TOOLS_RIG / "autorig.py"), str(Path(tmp) / "out"), "--tries", str(tries), "--kind", rig_type,
                 *(["--cape"] if cape else []), str(src)],
                cwd=folder, timeout=600 * tries + 600, env={**os.environ, "CUBLAS_WORKSPACE_CONFIG": ":4096:8"},
            )
            report_path, rig_path = Path(tmp) / "out" / "model_report.json", Path(tmp) / "out" / "model_rig.glb"
            if not report_path.is_file():
                raise RuntimeError(f"the rig worker stopped: {(done.stderr or done.stdout).strip()[-400:]}")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            if report.get("after", {}).get("kind") == "failed" or not rig_path.is_file():
                raise RuntimeError("no rig: " + "; ".join(report.get("steps") or [])[-400:])
            shutil.copyfile(rig_path, out_path)
    finally:
        if plain != in_path:
            plain.unlink(missing_ok=True)
    report["before"] = {"triangles": _triangles_in_file(in_path)}  # declared counts: right for packed files too
    report["after"]["triangles"] = _triangles_in_file(out_path)
    return report


OPERATIONS: dict[str, Callable[[Path, Path, dict[str, Any]], dict[str, Any]]] = {
    "print_prep": print_prep,
    "game_prep": game_prep,
    "auto_rig": auto_rig,
}


def extra_key(output_key: str, name: str) -> str:
    """Where an extra file goes: next to the main one, tools/abc.glb -> tools/abc-alternate.glb; a name with
    its own extension keeps it, tools/abc.glb + preview.png -> tools/abc-preview.png."""
    ext = "" if "." in name else ".glb"
    return f"{output_key[:-4]}-{name}{ext}" if output_key.endswith(".glb") else f"{output_key}-{name}"


class MemoryLimitError(RuntimeError):
    """The model needs more memory than the worker has."""


def _rss(pid: int) -> int:
    """Resident memory of a process and its children, in bytes; 0 when it can't be read."""
    try:
        import psutil  # dev machines have it; the worker image may not
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            p = psutil.Process(pid)
            return sum(q.memory_info().rss for q in [p, *p.children(recursive=True)])
        except psutil.Error:
            return 0
    total, todo, page = 0, [pid], os.sysconf("SC_PAGE_SIZE")
    while todo:  # Linux: /proc, with each thread's children
        p = todo.pop()
        try:
            total += int(Path(f"/proc/{p}/statm").read_text().split()[1]) * page
            for task in Path(f"/proc/{p}/task").iterdir():
                todo += [int(c) for c in (task / "children").read_text().split()]
        except (OSError, ValueError):
            continue
    return total


def _kill_tree(pid: int) -> None:
    """Stop a process and everything it started (Blender, node, a pool of ray casters): killing the process alone
    leaves its children running on, holding their memory. The process leads its own group (_child, _run_tree)."""
    import signal

    if os.name == "posix":
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)


def _child(operation: str, in_path: str, out_path: str, params: dict[str, Any], result: str,
           trace=None, retry=False) -> None:
    """Runs in its own process: the tool, and its report as JSON for the parent; a refusal or failure goes back
    the same way, so the user reads the tool's own reason."""
    if os.name == "posix":
        os.setsid()  # its own group: _kill_tree takes its Blender, node and pools with it
    if trace:
        os.environ[monitor.TRACE] = trace
        tempfile.tempdir = os.environ["TMPDIR"] = str(Path(trace).parent)
        if retry:
            os.environ.pop("PW_GAME_GEOMETRY", None)
            monitor.stage("legacy", route="legacy")
    try:
        report = OPERATIONS[operation](Path(in_path), Path(out_path), params)
    except Exception as exc:
        if not isinstance(exc, (ValueError, RuntimeError)) and not trace:
            raise
        if trace:
            monitor.failure("timeout" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__)
        Path(result).write_text(json.dumps({"failed": type(exc).__name__, "reason": str(exc)}), encoding="utf-8")
        return
    Path(result).write_text(json.dumps(report), encoding="utf-8")


def _guarded(operation: str, in_path: Path, out_path: Path, params: dict[str, Any], *, attempt=None) -> dict[str, Any]:
    """The tool in a child process, its memory looked at every half second: past TOOLS_MEMORY_GB it is stopped
    and MemoryLimitError raised, so the worker lives on instead of the container's limit killing it mid-job."""
    import multiprocessing
    import time

    limit = TOOLS_MEMORY_GB * 2**30
    result = out_path.with_suffix(".report.json")
    proc = multiprocessing.get_context("spawn").Process(
        target=_child, args=(operation, str(in_path), str(out_path), params, str(result)),
        kwargs={"trace": str(attempt.path), "retry": attempt.retry} if attempt else {}
    )  # not a daemon: game_prep starts its own pool of processes
    proc.start()
    peak = 0
    try:
        while proc.is_alive():
            peak = max(peak, _rss(proc.pid))
            if peak > limit:
                raise MemoryLimitError(f"needed more than {TOOLS_MEMORY_GB:g} GB")
            if attempt:
                attempt.update()
                if (attempt.current in ("visibility", "filter") and not attempt.retry
                        and attempt.fields.get("admission") != "fallback" and time.monotonic() - attempt.since > 600):
                    raise TimeoutError("game stage timed out")
                if (attempt.fields.get("primitiveCount") and attempt.fields.get("admission") != "fallback"
                        and time.monotonic() - attempt.started > BAKE_LIMIT_S):
                    attempt.fields["failure"] = "multi_primitive_timeout"
                    raise TimeoutError("combined geometry job timed out")
                proc.join(0.1)
            else:
                time.sleep(0.5)
        proc.join()
        if proc.exitcode != 0 or not result.is_file():
            if attempt:
                attempt.fields["failure"] = f"child_exit_{proc.exitcode}"
            raise RuntimeError(f"the tool stopped unexpectedly (exit {proc.exitcode})")
        report = json.loads(result.read_text(encoding="utf-8"))
        if "failed" in report:
            raise (ValueError if report["failed"] == "ValueError" else RuntimeError)(report["reason"])
        report.setdefault("timings", {})["peakGb"] = round(peak / 2**30, 2)
        return report
    finally:
        if attempt:
            attempt.peak = peak
            if os.name == "posix" and sys.exc_info()[0] is not None:
                _kill_tree(proc.pid)
        if proc.is_alive():  # stopped for memory, or this process was interrupted
            _kill_tree(proc.pid)
            if attempt and os.name == "posix" and proc.is_alive():
                proc.kill()  # may still be starting, before setsid()
            proc.join()
        result.unlink(missing_ok=True)


def run_operation(operation: str, in_path: Path, params: dict[str, Any]) -> tuple[Path, dict[str, Any], dict[str, Path]]:
    """Run one tool; returns the output GLB path, its report, and any extra files by name (the caller
    uploads them next to the main one and deletes them)."""
    fn = OPERATIONS.get(operation)
    if fn is None:
        raise ValueError(f"unknown operation: {operation}")
    fd, name = tempfile.mkstemp(suffix=".glb")
    os.close(fd)  # the tool writes it by name; an open handle would lock it on Windows
    out_path = Path(name)
    params = params or {}
    if operation not in GUARDED:
        report = fn(in_path, out_path, params)
    elif operation == "game_prep":
        try:
            if os.getenv("PW_GAME_GEOMETRY") == "1":
                report = monitor.run(_guarded, in_path, out_path, params)
            else:
                report = _guarded(operation, in_path, out_path, params)
        except MemoryLimitError as exc:
            raise MemoryLimitError(f"This model is too heavy for the game tool (it {exc}). Try a version with fewer triangles.") from None
    else:
        try:
            report = _guarded(operation, in_path, out_path, params)
        except MemoryLimitError as first:
            # Coarser merged detail (still under an FDM layer) cuts the triangles every later step pays for.
            try:
                report = _guarded(operation, in_path, out_path, {**params, "fineDetailMm": FINE_DETAIL_RETRY_MM})
            except MemoryLimitError:
                raise MemoryLimitError(
                    f"This model is too detailed for the print tool (it {first}). Try a lower-detail version of it."
                ) from None
            report["steps"].insert(0, f"first try {first}: detail merged at {FINE_DETAIL_RETRY_MM:g} mm instead")
    extra = {name: Path(p) for name, p in (report.pop("extraFiles", None) or {}).items()}
    return out_path, report, extra
