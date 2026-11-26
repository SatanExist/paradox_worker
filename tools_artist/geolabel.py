# Body-part labels by distance INSIDE the body (idea of Maya Geodesic Voxel Bind, Dionne & de Lasa 2013): every
# interior voxel gets the bone whose segment it reaches first when walking only through the body volume, so a
# touching but separate surface (hip flap next to the forearm) is labelled by the path through the body, not by
# straight-line closeness. Bone segment = head -> first child's head (glTF keeps no tails); leaf: head -> tail.
# MODE plain: every interior step costs its length.  MODE depth: step cost / depth (distance to the skin), so a
# path through a thin contact (a few voxels deep) is expensive and the body's thick middle (where bones are) cheap.
# Shortest paths on a graph of the INSIDE voxels only (26 neighbours, step a->b costs (cost_a + cost_b) / 2 * step
# length: the cost model of skimage's MCP_Geometric, checked equal on a test grid), multi-source Dijkstra (scipy
# csgraph, min_only): the body is ~12 % of its bounding grid, so this needs half the memory of MCP on the full grid
# (triposr 116 M cells: 5.5 vs 11 GB) and gives the same labels up to exact ties (99.97 %; closed surface byte-same).
# python geolabel.py sdf.npz segs.txt parents.txt MODE out.npz
import sys, time, numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
z = np.load(sys.argv[1]); S, lo, h = z['S'], z['lo'], float(z['h']); mode = sys.argv[4]
seg = {l.split()[0]: np.array([float(x) for x in l.split()[1:]]).reshape(2, 3) for l in open(sys.argv[2]) if l.strip()}
par = dict(l.split() for l in open(sys.argv[3]) if l.strip()); names = list(seg)
kids = {n: [k for k in names if par.get(k) == n] for n in names}
inside = S <= 0
N = int(inside.sum()); assert N < 2**31
cin = (np.ones(N) if mode == 'plain' else 1.0 / np.maximum(-S[inside], h / 2) * h).astype(np.float64)
idg = np.full(S.shape, -1, np.int32); idg[inside] = np.arange(N, dtype=np.int32)
starts = []; sid = []
for i, n in enumerate(names):
    a = seg[n][0]; b = seg[seg_k][0] if (seg_k := (kids[n][0] if kids[n] else None)) else seg[n][1]
    for t in np.linspace(0, 1, int(np.linalg.norm(b - a) / (h / 2)) + 2):
        v = np.round((a + t * (b - a)) / h - lo).astype(int)
        if (v >= 0).all() and (v < S.shape).all() and inside[tuple(v)]: starts.append(tuple(v)); sid.append(i)
print('seed voxels', len(starts), 'bones with seeds', len(set(sid)), 'of', len(names))
t = time.time()
X, Y, Zs = S.shape; R = []; C = []; W = []
for i in (-1, 0, 1):
    for j in (-1, 0, 1):
        for k in (-1, 0, 1):
            if (i, j, k) <= (0, 0, 0): continue                 # 13 of the 26 directions; the graph is undirected
            sa = (slice(max(0, -i), X - max(0, i)), slice(max(0, -j), Y - max(0, j)), slice(max(0, -k), Zs - max(0, k)))
            sb = (slice(max(0, i), X + min(0, i)), slice(max(0, j), Y + min(0, j)), slice(max(0, k), Zs + min(0, k)))
            a = idg[sa]; b = idg[sb]; m = (a >= 0) & (b >= 0); a = a[m]; b = b[m]; del m
            R.append(a); C.append(b); W.append((cin[a] + cin[b]) * (np.sqrt(i * i + j * j + k * k) / 2))
src = idg[tuple(np.array(starts).T)]; del idg, cin
R = np.concatenate(R); C = np.concatenate(C); W = np.concatenate(W)
G = csr_matrix((W, (R, C)), shape=(N, N)); del R, C, W
# a seed voxel shared by two bones (a joint ends one bone and starts the next) belongs to the LAST bone in list order
own = {}
for s_, i_ in zip(src.tolist(), sid): own[s_] = i_
src_u = np.array(sorted(own), np.int32)
_, _, sources = dijkstra(G, directed=False, indices=src_u, min_only=True, return_predecessors=True); del G
print(f'shortest paths {time.time() - t:.0f}s')
lut = np.full(N, -1, np.int16); lut[src_u] = [own[x] for x in src_u.tolist()]
labin = np.where(sources >= 0, lut[np.maximum(sources, 0)], -1).astype(np.int16)
lab = np.full(S.shape, -1, np.int16); lab[inside] = labin
print('unlabelled interior voxels', int((labin < 0).sum()), f'total {time.time() - t:.0f}s')
np.savez_compressed(sys.argv[5], lab=lab, names=np.array(names), lo=lo, h=h)
