# Watertight solid from any triangle soup (holes, unwelded seams, self-crossings): inside = generalized winding
# number > 1/2 (Jacobson et al. 2013, fast version Barill et al. 2018 in libigl), surface = marching cubes of
# (w - 1/2) on a grid of step h; the largest piece is kept. python wn_solid.py in.obj out.obj h
import sys, time, numpy as np, trimesh, igl
from skimage.measure import marching_cubes
m = trimesh.load(sys.argv[1], process=False); m = trimesh.Trimesh(m.vertices, m.faces, process=True); h = float(sys.argv[3])
V = np.ascontiguousarray(m.vertices, np.float64); F = np.ascontiguousarray(m.faces, np.int64)
lo = m.bounds[0] - 2 * h; n = np.ceil((m.bounds[1] + 2 * h - lo) / h).astype(int) + 1
t = time.time(); W = np.empty(n, np.float32); xs = lo[0] + h * np.arange(n[0]); ys = lo[1] + h * np.arange(n[1]); zs = lo[2] + h * np.arange(n[2])
YZ = np.stack(np.meshgrid(ys, zs, indexing='ij'), -1).reshape(-1, 2)
k = max(1, int(8e6 // len(YZ)))                       # ~8M query points per call (the call rebuilds its tree)
for i in range(0, n[0], k):
    xx = xs[i:i + k]; Q = np.c_[np.repeat(xx, len(YZ)), np.tile(YZ, (len(xx), 1))]
    W[i:i + k] = igl.fast_winding_number(V, F, Q).reshape(len(xx), n[1], n[2])
v, f, _, _ = marching_cubes(W, 0.5); v = v * h + lo
s = trimesh.Trimesh(v, f, process=True); s = max(s.split(only_watertight=False), key=lambda p: len(p.faces))
if s.volume < 0: s.invert()
print(f'WN grid {tuple(n)} {time.time() - t:.0f}s, solid faces {len(s.faces)}, watertight {s.is_watertight}, volume {s.volume:.4f}')
s.export(sys.argv[2])
