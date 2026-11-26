# Rings without slivers: the joint rings are cut on the DENSE voxel surface (rings.py), then CGAL isotropic
# remeshing (repeatable) rebuilds the whole surface at the target cell with the ring edges as CONSTRAINED
# edges (split/collapsed along the ring, never off it; protect=False, CGAL's feature-preserving mode).
# The ring loops in the result are found again as edges lying exactly on the joint planes and written as
# QuadWild sharp features.  python cgal_rings.py vox_main_ring.obj vox_main_ring.sharp N out.obj out.sharp
import os, sys, time, subprocess, collections, numpy as np, trimesh
src, src_sharp, N, out_obj, out_sharp = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]
m = trimesh.load(src, process=False); size = np.linalg.norm(m.extents)
edge = float(np.sqrt(4 * m.area / (np.sqrt(3) * N)))
L = open(src_sharp).read().split('\n')[1:]
off = out_obj + '.in.off'; m.export(off)
m2 = trimesh.load(off, process=False)   # the exact floats CGAL will read (same text, correctly rounded parse)
assert len(m2.vertices) == len(m.vertices) and (m2.faces == m.faces).all()
ring = set()
for l in L:
    if not l.strip(): continue
    _, f, k = map(int, l.split(',')); a, b = m.faces[f][k], m.faces[f][(k + 1) % 3]
    ring.add(tuple(sorted((tuple(m2.vertices[a]), tuple(m2.vertices[b])))))
# The remesh runs in remesh_guard (C++, CGAL 6.0.1, same algorithm and settings as the Python bindings: 6 iterations,
# ring edges constrained, protect off), whose checks also reject FOLDS (two neighbours back to back): stock CGAL lets
# its edge collapse glue two faces back to back on thin walls and touching sheets, and QuadWild cuts every fold open,
# which was the cause of the holes in the quads (remesh_guard/remesh_guard.cpp).
ri = {tuple(m2.vertices[i]): i for i in range(len(m2.vertices))}
rings_txt = out_obj + '.rings.txt'
with open(rings_txt, 'w') as fr:
    for a_, b_ in sorted(ring): fr.write(f'{ri[a_]} {ri[b_]}\n')
exe = os.environ.get('REMESH_GUARD', '')
if not exe or not os.path.isfile(exe): sys.exit('cgal_rings3 needs REMESH_GUARD (the remesh_guard executable)')
t = time.time(); res = out_obj + '.remesh.txt'
done = subprocess.run([exe, off, rings_txt, repr(edge), '6', 'guard', res], capture_output=True, text=True)
if done.returncode: sys.exit(f'remesh_guard failed: {(done.stderr or done.stdout)[-500:]}')
print(done.stdout.strip().splitlines()[0])
VV = []; FF = []
for l in open(res):
    if l[0] == 'v': VV.append([float(x) for x in l.split()[1:]])
    elif l[0] == 'f': FF.append([int(x) for x in l.split()[1:]])
r = trimesh.Trimesh(np.array(VV), np.array(FF), process=False)
print('remesh', len(r.faces), 'faces, watertight', r.is_watertight, f'{time.time() - t:.0f}s')
# ring edges in the result: constrained vertices never leave the ring, so each ring is again a closed loop of
# edges lying exactly in its joint plane and going around the pivot (same search as rings.py, without cutting)
R2 = open(__file__.replace('cgal_rings3.py', 'rings3.py')).read()
exec(R2[R2.index('P = {'):R2.index('m = trimesh.load')])
planes = []
for name, j, up, down in R:
    o = P[j]; a = unit(P[down] - o)
    if up is not None: a = unit(unit(o - P[up]) + a)
    planes.append((name, o, a))
E = r.edges_unique; cand_all = []
for name, o, a in planes:
    d = (r.vertices - o) @ a; on = np.abs(d) < 1e-6 * size
    cand = E[on[E[:, 0]] & on[E[:, 1]]]; adj = collections.defaultdict(list)
    for u, v in cand: adj[u].append(v); adj[v].append(u)
    t1 = unit(np.cross(a, [1, 0, 0] if abs(a[0]) < 0.9 else [0, 1, 0])); t2 = np.cross(a, t1)
    seen = set(); best = None
    for s0 in adj:
        if s0 in seen: continue
        comp = []; st = [s0]; seen.add(s0)
        while st:
            x = st.pop(); comp.append(x)
            for y in adj[x]:
                if y not in seen: seen.add(y); st.append(y)
        if any(len(adj[x]) != 2 for x in comp): continue
        order = [comp[0]]; prev = None
        while True:
            nx = [y for y in adj[order[-1]] if y != prev][0]
            if nx == order[0]: break
            prev = order[-1]; order.append(nx)
        q = r.vertices[order + [order[0]]] - o; th = np.unwrap(np.arctan2(q @ t2, q @ t1)); wind = round((th[-1] - th[0]) / (2 * np.pi))
        per = np.linalg.norm(np.diff(r.vertices[order + [order[0]]], axis=0), axis=1).sum()
        if wind != 0 and (best is None or per < best[0]): best = (per, [(order[k], order[(k + 1) % len(order)]) for k in range(len(order))])
    if best: cand_all += best[1]; print(f'{name:11s} ring: {len(best[1])} edges, length {best[0]:.3f}')
    else: print(f'{name:11s} NO ring')
cand = np.array(cand_all)
fe = {}
for fi, f in enumerate(r.faces):
    for k in range(3): fe.setdefault((min(f[k], f[(k + 1) % 3]), max(f[k], f[(k + 1) % 3])), (fi, k))
lines = [f'1,{fe[(min(u, v), max(u, v))][0]},{fe[(min(u, v), max(u, v))][1]}' for u, v in cand]
r.export(out_obj); open(out_sharp, 'w').write(f'{len(lines)}\n' + '\n'.join(lines) + '\n')
e = np.linalg.norm(r.vertices[r.faces][:, [1, 2, 0]] - r.vertices[r.faces], axis=2); q = 4 * np.sqrt(3) * r.area_faces / (e ** 2).sum(1)
a = np.degrees(r.face_adjacency_angles)
print(f'quality min {q.min():.3f}  <0.1: {(q < 0.1).sum()}  folds>150: {(a > 150).sum()}')
