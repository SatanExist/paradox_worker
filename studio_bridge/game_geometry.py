"""Static, full-bake geometry bridge. Invoked by game.mjs in a private job directory."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from game_monitor import stage, failure

import igl
import numpy as np

BIN = Path(__file__).resolve().parents[1] / "native/game_geometry/bin"


def inspect(x, f):
    # EXP-040. The boundary fan at infinity must be manifold as well.
    edge_ok = igl.is_edge_manifold(f)[0]
    fans_ok = igl.is_vertex_manifold(f).all()
    closed_ok = igl.is_edge_manifold(igl.connect_boundary_to_infinity(x, f)[1])[0]
    directed = f[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2)
    conflicts = len(directed) - len(np.unique(directed[:, 0]*len(x) + directed[:, 1]))
    return edge_ok and closed_ok and fans_ok and not conflicts


def prepare():
    positions = np.fromfile("positions.bin", "<f4").reshape(-1, 3)
    triangles = np.fromfile("indices.bin", "<u4").reshape(-1, 3)
    if not len(triangles) or triangles.max() >= len(positions) or not np.isfinite(positions).all():
        raise ValueError("invalid input mesh")
    used, sel = np.unique(triangles, return_inverse=True)
    x, inverse = np.unique(positions[used].astype(float), axis=0, return_inverse=True)
    f = inverse.ravel()[sel.reshape(-1, 3)].astype(np.int64)
    if (x*x).sum(axis=1).max() > 4:
        raise ValueError("expected normalized geometry")
    a, b, c = x[f].transpose(1, 0, 2)
    keep = np.flatnonzero(np.any(np.cross(b-a, c-a), axis=1))
    unique = np.unique(np.sort(f[keep], axis=1), axis=0, return_index=True)[1]
    src = keep[np.sort(unique)]
    if not len(src):
        raise ValueError("empty after cleanup")
    direct = inspect(x, f)
    origin, ids = np.unique(f[src], return_inverse=True)
    ids = ids.reshape(-1, 3)
    ok = direct if len(src) == len(f) else inspect(x[origin], ids)
    if not ok:
        ids, split = igl.split_nonmanifold(ids)
        origin = origin[split]
        ok = inspect(x[origin], ids)
    if not ok or not np.array_equal(origin[ids], f[src]):
        raise ValueError("invalid prepared topology")
    return x[origin].astype("<f4"), ids.astype("<u4"), origin


def write_mesh(path, x, f):
    with open(path, "wb") as fp:
        np.array([len(x), len(f)], "<u4").tofile(fp)
        x.tofile(fp)
        f.tofile(fp)


def execute(name, *args):
    exe = BIN/(name + (".exe" if os.name == "nt" else ""))
    try:
        proc = subprocess.run([exe, *args], timeout=540, text=True, capture_output=True)
    except subprocess.TimeoutExpired:
        failure("timeout")
        raise
    if proc.returncode:
        failure(f"{name}_exit_{proc.returncode}")
        raise RuntimeError(f"{name} exited {proc.returncode}: {proc.stderr[-300:]}")
    return proc.stdout.split()


def simplify(x, f, locked, budget):
    with open("core.in", "wb") as fp:
        np.array([44, len(x), len(f), budget, 0], "<u4").tofile(fp)
        x.tofile(fp)
        f.tofile(fp)
        (locked.astype("u1")*2).tofile(fp)
    stats = execute("core", "core.in", "core.out", "--parallel")
    if stats[0] != "target_reached":
        failure("budget_blocked")
        raise ValueError("core blocked above budget")


def reduce_shell(budget):
    # wrap qem has a fixed target. Its CLI and core use the same Mesh.run and binary XYZ/face layout.
    with open("shell.bin", "rb") as fp:
        n, m = map(int, np.fromfile(fp, "<u4", 2))
        x = np.fromfile(fp, "<f4", n*3).reshape(n, 3)
        f = np.fromfile(fp, "<u4", m*3).reshape(m, 3)
    simplify(x, f, np.zeros(n, dtype=bool), budget)
    with open("core.out", "rb") as fp:
        n, m = map(int, np.fromfile(fp, "<u4", 2))
        y = np.fromfile(fp, "<f4", n*3).reshape(n, 3)
        g = np.fromfile(fp, "<u4", m*3).reshape(m, 3)
    # Projection reads only the compact mesh, without the direct path's provenance.
    write_mesh("qem.bin", y, g)


def run(budget, alpha_mode="OPAQUE"):
    if not 500 <= budget <= 200_000:
        raise ValueError("invalid triangle budget")
    stage("exp040")
    start = time.monotonic()
    x, f, origin = prepare()
    locked = np.bincount(origin)[origin] > 1
    owner = np.arange(len(x), dtype="<i4")
    _, first, groups = np.unique(origin[locked], return_index=True, return_inverse=True)
    owner[locked] = owner[locked][first][groups.ravel()]
    write_mesh("input.bin", x, f)
    owner.tofile("copies.bin")
    stage("router")
    prepared = time.monotonic()
    info = dict(item.split("=") for item in execute("route", BIN/"views.txt"))
    route = info["route"]
    info = {k: (v if k == "route" else int(v)) for k, v in info.items()}
    # Exterior wrapping would erase enclosed objects, even with a full visibility mask.
    if route == "B" and alpha_mode in ("BLEND", "MASK"):
        info["detectedRoute"] = route
        info["route"] = route = "A"
    stage("core", route=route)
    routed = time.monotonic()
    if route == "A":
        simplify(x, f, locked, budget)
        output = "core.out"
    elif route == "B":
        for step in ("udf", "dualmc", "qem", "project"):
            if step == "qem" and budget != 20_000:
                reduce_shell(budget)
            else:
                execute("wrap", step)
        output = "final.bin"
    else:
        raise ValueError("invalid route")
    with open(output, "rb") as fp:
        n, m = map(int, np.fromfile(fp, "<u4", 2))
        if not (0 < m <= budget and 0 < n <= m*3):
            raise ValueError("invalid native output size")
        y = np.fromfile(fp, "<f4", n*3).reshape(n, 3)
        g = np.fromfile(fp, "<u4", m*3).reshape(m, 3)
        if g.max() >= n or not np.isfinite(y).all():
            raise ValueError("invalid native output")
        if route == "A":
            ids = np.fromfile(fp, "<u4", m)
            rep = np.fromfile(fp, "<u4", len(x))
            if len(rep) != len(x) or not np.array_equal(rep[f[ids]], g):
                raise ValueError("invalid vertex provenance")
            if not np.array_equal(y[rep[locked]], y[rep[owner[locked]]]):
                raise ValueError("torn seam")
        if fp.read(1):
            raise ValueError("trailing data")
    write_mesh("mesh.bin", y, g)
    stage("geometry")
    info.update(targetTris=budget, prepareSec=prepared-start, routeSec=routed-prepared, coreSec=time.monotonic()-routed,
                sha256=hashlib.sha256(Path(output).read_bytes()).hexdigest())
    # Optional test-only artifacts, selected by the local operator, never by job params.
    if dest := os.environ.get("PW_GEOMETRY_AUDIT_DIR"):
        for name in ("input.bin", output, "qem.bin" if route == "B" else "copies.bin"):
            shutil.copyfile(name, Path(dest)/name)
    print(json.dumps(info))


if __name__ == "__main__":
    run(int(sys.argv[1]), *sys.argv[2:])
