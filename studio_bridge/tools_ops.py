"""Tools on a finished model — the work itself, shared by the RunPod tools worker and local runs.

Each tool takes a GLB on disk and writes a new GLB plus a report (checks before and after).
No GPU and no network here: the caller downloads the input and uploads the result.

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
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from studio_bridge.mesh_repair import load_glb_mesh, mesh_stats


TOOLS_NODE = Path(os.getenv("TOOLS_NODE_DIR", Path(__file__).resolve().parents[1] / "tools_node"))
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
GUARDED = {"print_prep"}
SOLID_STEPS = {
    "repair": "made one closed solid (holes patched)",
    "restored": "made one closed solid (holes patched, lost pieces given back)",
    "filled": "made one closed solid (hollow skin filled, its own surface kept)",
    "solidify": "made one closed solid (hollow skin filled)",
    "wrap": "made one closed solid (wrapped 0.5 mm)",
}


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


def _load(path: Path):
    """Load for mesh work, refusing a model that came out empty or flat rather than 'fixing' it."""
    plain = _unpacked(path)
    try:
        mesh = load_glb_mesh(plain)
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
    # The other way out of thin walls: print it bigger. The size where the thickening would grow nothing (see
    # holds_at_scale) when it fits the printer; else how much of it holds at the biggest size that fits. The same for
    # printers holding thinner walls (walls scale with the size: one holding half the wall needs half the size).
    grown = (solid or {}).get("thickened") or {}
    if float(grown.get("holdsAtScale") or 0) > 1:
        try:
            from studio_bridge.print_solid import PRINTERS, holds_share, plate_fit

            mm_body = trimesh.Trimesh(np.asarray(body.vertices) * to_mm, body.faces, process=False)
            print_mm = float(height_mm or work_mm)  # the plate is checked at the print size, the walls were at work_mm

            def option(p):  # (height where all holds, biggest height that fits, share holding there), in work_mm terms
                ratio = p.min_wall_mm / printer.min_wall_mm
                biggest = print_mm * (plate["scale"] if p is printer and plate is not None else plate_fit(mm_body, p)["scale"])
                return work_mm * float(grown["holdsAtScale"]) * ratio, biggest, holds_share(grown.get("holdCurve"), biggest / work_mm / ratio)

            hold_mm, max_mm, share = option(printer)
            if hold_mm <= max_mm:
                text = f"printed at a height of {np.ceil(hold_mm):g} mm or more, the walls hold as modelled: nothing needs thickening"
            else:  # one way out named, not a row of shares: the one that fits whole, else the one that comes closest
                text = "printing bigger won't replace the thickening"
                if printer.name == "fdm":
                    others = [(f"a {n:g} mm nozzle", option(printer_for("fdm", n))) for n in (0.25,) if n < (printer.nozzle_mm or 0.4)]
                    others.append(("resin", option(PRINTERS["resin"])))
                    whole = [(name, o) for name, o in others if o[0] <= o[1]]
                    if whole:
                        name, o = whole[0]
                        text += f"; with {name} the walls hold as modelled from a height of {np.ceil(o[0]):g} mm"
                    else:
                        name, o = max(others, key=lambda no: no[1][2])
                        text += f"; {name} comes closest: {o[2] * 100:.0f} % of it holds as modelled at {np.floor(o[1]):g} mm high"
            steps.append(text)
            if thin is not None:
                thin["holdsFromHeightMm"], thin["holdsShareAtMax"] = round(hold_mm, 1), round(share, 3)
        except Exception as exc:  # a report extra: never worth failing the print for
            print(f"print size for the walls not checked: {exc}")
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


def _export_print(parts: dict[str, Any], path: Path) -> None:
    """One node per part ("body", "floating"), so the studio can tint the pieces the user may remove.
    One plain material: a print has no texture, and a clay look shows the shape best."""
    import numpy as np
    import trimesh

    scene = trimesh.Scene()
    for name, m in parts.items():
        if m is None:
            continue
        m.visual = trimesh.visual.TextureVisuals(
            material=trimesh.visual.material.PBRMaterial(
                baseColorFactor=np.array([200, 196, 188, 255], dtype=np.uint8),
                metallicFactor=0.0,
                roughnessFactor=0.9,
            )
        )
        scene.add_geometry(m, geom_name=name, node_name=name)
    scene.export(path, file_type="glb", include_normals=True)  # without normals three.js renders it black


OPERATIONS: dict[str, Callable[[Path, Path, dict[str, Any]], dict[str, Any]]] = {
    "print_prep": print_prep,
}


def extra_key(output_key: str, name: str) -> str:
    """Where an extra file goes: next to the main one, tools/abc.glb -> tools/abc-alternate.glb."""
    return f"{output_key[:-4]}-{name}.glb" if output_key.endswith(".glb") else f"{output_key}-{name}"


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


def _child(operation: str, in_path: str, out_path: str, params: dict[str, Any], result: str) -> None:
    """Runs in its own process: the tool, and its report as JSON for the parent."""
    report = OPERATIONS[operation](Path(in_path), Path(out_path), params)
    Path(result).write_text(json.dumps(report), encoding="utf-8")


def _guarded(operation: str, in_path: Path, out_path: Path, params: dict[str, Any]) -> dict[str, Any]:
    """The tool in a child process, its memory looked at every half second: past TOOLS_MEMORY_GB it is stopped
    and MemoryLimitError raised, so the worker lives on instead of the container's limit killing it mid-job."""
    import multiprocessing
    import time

    limit = TOOLS_MEMORY_GB * 2**30
    result = out_path.with_suffix(".report.json")
    proc = multiprocessing.get_context("spawn").Process(
        target=_child, args=(operation, str(in_path), str(out_path), params, str(result)), daemon=True
    )
    proc.start()
    peak = 0
    try:
        while proc.is_alive():
            peak = max(peak, _rss(proc.pid))
            if peak > limit:
                proc.kill()
                proc.join()
                raise MemoryLimitError(f"needed more than {TOOLS_MEMORY_GB:g} GB")
            time.sleep(0.5)
        proc.join()
        if proc.exitcode != 0 or not result.is_file():
            raise RuntimeError(f"the tool stopped unexpectedly (exit {proc.exitcode})")
        report = json.loads(result.read_text(encoding="utf-8"))
        report.setdefault("timings", {})["peakGb"] = round(peak / 2**30, 2)
        return report
    finally:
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
