"""Collision for game_prep (collision: true): convex pieces that hug the model, for game physics.

Engines collide with a few simple convex shapes, not with the model's triangles. CoACD (MIT, deterministic with a
fixed seed) cuts the model into up to 16 convex pieces of up to 64 points each (Unreal's own auto-collision limit is
16 pieces; a 64-point piece has at most 124 triangles, under Unity's 255 for a convex collider). With 32 points the
pieces shaved rounded corners (drill: a quarter of the surface stuck out, up to 2.3 % of its size); with 64, 4.5 %
and 1.3 %, the same fit elsewhere and the same time (trial 2026-11-12).

The pieces are made from the ORIGINAL, in a separate process that starts together with the job, so it runs while the
model is cut and baked. Trial 2026-11-12 (drill, skeleton, mech): the bake wasn't slowed, the wait added was only what
CoACD ran past the bake (0 / ~25 / ~75 s), and the pieces fit as well as pieces made from the finished model.

Out: extraFiles["collision.glb"] (one mesh per piece, nodes UCX_model_00, UCX_model_01, ...: Unreal's collision
naming; in Unity, a convex Mesh Collider per piece), after.collision, and the pieces themselves for the Godot package.
Known weak spot: thin parts sticking out (the drill's chuck) can stay outside every piece.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

MAX_PIECES = 16
MAX_POINTS = 64
# CoACD's tree search (MCTS) per cut: 50 tries instead of its default 150. CoACD first splits to its concavity goal
# (~48 pieces on the mech) and then merges down to our 16, so most of the search is spent on cuts the merge undoes.
# Trial 2026-11-26 on 6 models: -26..-48 % time (mech 154 -> 84 s), the same fit (surface outside the pieces
# unchanged, farthest point outside +0.15 % of the size at most), same bytes on a repeat, pieces look the same.
# Raising the concavity goal instead (0.1) was faster but left the drill with 5 pieces and 4.4 % of it outside.
MCTS_ITERATIONS = 50
LIMIT_S = 900  # from the job's start; a slow server gets this long, then the job goes on without collision


class Collision:
    """Started with the job; finish() collects the pieces once the model is done."""

    def __init__(self, in_path: Path):
        fd, name = tempfile.mkstemp(suffix=".npz")
        os.close(fd)
        self.out = Path(name)
        self.started = time.time()
        self.proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), str(in_path), str(self.out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )

    def stop(self) -> None:
        """The job failed or is done: no process left behind, no temp file."""
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate()
        self.out.unlink(missing_ok=True)

    def finish(self, report: dict[str, Any], shift: list[float] | None) -> list | None:
        """Waits for the pieces, moves them where the job moved the model, writes collision.glb. Returns the pieces
        (a list of (points, triangles)) for the Godot package, or None with a step that says why. Never fails the job."""
        import numpy as np

        after, steps = report["after"], report["steps"]
        if shift is None:  # every cut reports it; without it the pieces can't be put on the model
            self.stop()
            after["collision"] = {"why": "the job didn't say where it put the model"}
            steps.append("no collision: the job didn't say where it put the model")
            return None
        job_done = time.time()
        try:
            _, err = self.proc.communicate(timeout=max(1.0, LIMIT_S - (job_done - self.started)))
        except subprocess.TimeoutExpired:
            self.stop()
            after["collision"] = {"why": f"took over {LIMIT_S} s"}
            steps.append(f"no collision: making it took over {LIMIT_S} s")
            return None
        waited = round(time.time() - job_done, 1)
        if self.proc.returncode != 0:
            why = (err or "").strip().splitlines()[-1:] or ["it stopped"]
            self.out.unlink(missing_ok=True)
            after["collision"] = {"why": why[0][:160]}
            steps.append(f"no collision: {why[0][:160]}")
            return None
        with np.load(self.out) as z:
            pieces = [(z[f"v{i}"] + np.asarray(shift, float), z[f"f{i}"]) for i in range(int(z["n"]))]
            made_s = float(z["seconds"])
        self.out.unlink(missing_ok=True)
        path = _write_glb(pieces)
        report.setdefault("extraFiles", {})["collision.glb"] = str(path)
        after["collision"] = {"file": "collision.glb", "pieces": len(pieces), "points": int(sum(len(v) for v, _ in pieces)),
                              "seconds": round(made_s, 1), "waitedS": waited}
        steps.append(f"collision.glb: {len(pieces)} convex pieces made from the original alongside the job "
                     f"({round(made_s)} s, {waited} s of it after the model was done)")
        return pieces


def _write_glb(pieces: list) -> Path:
    import trimesh

    scene = trimesh.Scene()
    for i, (v, f) in enumerate(pieces):
        scene.add_geometry(trimesh.Trimesh(v, f, process=False), node_name=f"UCX_model_{i:02d}", geom_name=f"collision_{i:02d}")
    fd, name = tempfile.mkstemp(suffix=".glb")
    os.close(fd)
    Path(name).write_bytes(scene.export(file_type="glb"))
    return Path(name)


def _volume(points):
    from scipy.spatial import ConvexHull, QhullError

    try:
        return ConvexHull(points).volume
    except (QhullError, ValueError):  # flat or too few points: no volume
        return 0.0


def _hull(points, max_points: int):
    """The convex hull of the points with at most max_points corners: the quickhull with a corner limit (PhysX's and
    V-HACD's way): start from the extreme points and keep adding the corner farthest outside, so what is cut off is
    the least. Same points in, same piece out."""
    import numpy as np
    from scipy.spatial import ConvexHull, QhullError

    try:
        corners = points[ConvexHull(points).vertices]
    except (QhullError, ValueError):
        corners = points[ConvexHull(points, qhull_options="QJ").vertices]
    corners = corners[np.lexsort(corners.T[::-1])]  # order no longer depends on qhull's
    if len(corners) > max_points:
        keep = sorted({int(i) for k in range(3) for i in (corners[:, k].argmin(), corners[:, k].argmax())})
        while len(keep) < max_points:
            try:
                planes = ConvexHull(corners[keep]).equations
            except QhullError:  # still flat: the farthest point from the kept ones
                far = ((corners[:, None] - corners[keep][None]) ** 2).sum(-1).min(1)
            else:
                far = (corners @ planes[:, :3].T + planes[:, 3]).max(1)
            far[keep] = -np.inf
            keep.append(int(far.argmax()))
        corners = corners[sorted(keep)]
    hull = ConvexHull(corners, qhull_options="QJ")
    faces = hull.simplices.copy()
    # qhull's triangles face either way: turn each one to face out from the middle
    centre = corners.mean(0)
    tri = corners[faces]
    inward = (np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]) * (tri.mean(1) - centre)).sum(1) < 0
    faces[inward] = faces[inward][:, ::-1]
    used = np.unique(faces)
    return corners[used], np.searchsorted(used, faces)


def _merged_down(clouds: list, max_pieces: int, max_points: int) -> list:
    """Join pieces until there are max_pieces, cheapest join first: the cost is the empty space the join adds (the
    joined hull's volume minus both pieces'), V-HACD's merge rule. CoACD merges only pieces nearer than its concavity
    goal, so a model of many far-apart parts (a set of separate objects, scattered debris) came back with hundreds or
    thousands of pieces (confetti_10000: 4368) past the 16 engines take. Pairs whose boxes don't touch are costed by
    the joined box like V-HACD does (no hull needed: far-apart pairs are never the cheap ones), so thousands of pieces
    take seconds. Same pieces in, same pieces out."""
    import numpy as np

    clouds = [np.asarray(c, float) for c in clouds]
    vol = np.array([_volume(c) for c in clouds])
    lo = np.array([c.min(0) for c in clouds])
    hi = np.array([c.max(0) for c in clouds])
    n = len(clouds)
    alive = np.ones(n, bool)

    def costs(i: int, js: np.ndarray) -> np.ndarray:
        box = np.prod(np.maximum(hi[js], hi[i]) - np.minimum(lo[js], lo[i]), axis=1)
        out = box - vol[js] - vol[i]
        touch = np.all((lo[js] <= hi[i]) & (hi[js] >= lo[i]), axis=1)
        for k in np.flatnonzero(touch):
            out[k] = _volume(np.vstack([clouds[i], clouds[js[k]]])) - vol[js[k]] - vol[i]
        return out

    cost = np.full((n, n), np.inf, np.float32)
    for i in range(1, n):
        cost[i, :i] = costs(i, np.arange(i))
        cost[:i, i] = cost[i, :i]
    np.fill_diagonal(cost, np.inf)
    best = cost.argmin(1)  # each row's cheapest partner, so a step reads n numbers, not n x n
    for _ in range(n - max_pieces):
        rows = cost[np.arange(n), best]
        i = int(rows.argmin())
        i, j = sorted((i, int(best[i])))
        clouds[i] = _hull(np.vstack([clouds[i], clouds[j]]), 10 ** 9)[0]  # all corners kept while joining
        vol[i], lo[i], hi[i] = _volume(clouds[i]), clouds[i].min(0), clouds[i].max(0)
        alive[j] = False
        cost[j, :] = cost[:, j] = np.inf
        others = np.flatnonzero(alive)
        others = others[others != i]
        cost[i, others] = cost[others, i] = costs(i, others)
        stale = np.flatnonzero(alive & ((best == i) | (best == j)))
        best[stale] = cost[stale].argmin(1)
        best[i] = cost[i].argmin()
        better = others[cost[others, i] < cost[others, best[others]]]
        best[better] = i
    return [_hull(clouds[i], max_points) for i in np.flatnonzero(alive)]


def _make(in_path: Path, out: Path) -> None:
    """In the separate process: the original in, the pieces out (in the original's place)."""
    import numpy as np
    import coacd

    from studio_bridge.tools_ops import _load

    began = time.time()
    coacd.set_log_level("error")
    mesh = _load(in_path, shape_only=True)  # unpacks Draco / meshopt; refuses an empty or flat model
    pieces = coacd.run_coacd(coacd.Mesh(np.asarray(mesh.vertices, float), np.asarray(mesh.faces, np.int64)),
                             max_convex_hull=MAX_PIECES, max_ch_vertex=MAX_POINTS, decimate=True, seed=0,
                             mcts_iterations=MCTS_ITERATIONS)
    pieces = [(np.asarray(v, float), np.asarray(f, np.int64)) for v, f in pieces if len(v) >= 4 and len(f) >= 4]
    if not pieces:
        raise RuntimeError("CoACD found no pieces")
    if len(pieces) > MAX_PIECES:
        pieces = _merged_down([v for v, _ in pieces], MAX_PIECES, MAX_POINTS)
    arrays = {"n": np.array(len(pieces)), "seconds": np.array(time.time() - began)}
    for i, (v, f) in enumerate(pieces):
        arrays[f"v{i}"], arrays[f"f{i}"] = v, f
    np.savez(out, **arrays)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    _make(Path(sys.argv[1]), Path(sys.argv[2]))
