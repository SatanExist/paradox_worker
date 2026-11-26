# (rings2: snaps near-plane points first)
# Joint rings: plane through each joint pivot, across the bone (bisector of the bone above and below for a bent
# joint); the surface is cut along the plane (triangles split, nothing moves) and the cut loop that goes AROUND
# the pivot (winding about the pivot in the plane != 0; the shortest such loop) is written as QuadWild sharp
# features, so the quad layout has an edge loop exactly there, as artists place the main joint loop.
import sys, numpy as np, trimesh, collections
src, out_obj, out_sharp, out_rings = sys.argv[1:5]
P = {}   # joint positions from the rig (env SEGS = segs.txt: name head tail, OBJ coords); rings3: any rig
import os
_sp = os.environ.get('SEGS', '')   # empty: the skeleton has no humanoid roles (roles.py) -> no rings
_seg = {l.split()[0]: [float(x) for x in l.split()[1:]] for l in open(_sp) if l.strip()} if _sp else {}
_par = {l.split()[0]: l.split()[1] for l in open(_sp.replace('segs.txt', 'parents.txt')) if l.strip()} if _sp else {}
for k, v in _seg.items(): P[k] = np.array(v[:3])
for side in ('Left', 'Right'):     # wrist plane direction: hand head -> first child head (finger) or the hand's tail
    if side + 'HandIndex1' not in P and side + 'Hand' in _seg:
        kids = sorted(k for k, p in _par.items() if p == side + 'Hand')
        P[side + 'HandIndex1'] = P[kids[0]] if kids else np.array(_seg[side + 'Hand'][3:])
def unit(v): return v / np.linalg.norm(v)
# (name, joint, bone above -> joint, joint -> bone below)
R_ALL = [('L shoulder','LeftArm',None,'LeftForeArm'), ('L elbow','LeftForeArm','LeftArm','LeftHand'), ('L wrist','LeftHand','LeftForeArm','LeftHandIndex1'),
     ('R shoulder','RightArm',None,'RightForeArm'), ('R elbow','RightForeArm','RightArm','RightHand'), ('R wrist','RightHand','RightForeArm','RightHandIndex1'),
     ('L hip','LeftUpLeg',None,'LeftLeg'), ('L knee','LeftLeg','LeftUpLeg','LeftFoot'), ('R hip','RightUpLeg',None,'RightLeg'), ('R knee','RightLeg','RightUpLeg','RightFoot'),
     ('neck','Neck','Spine2','Head')]
# plane rings only where a limb goes on as a tube on both sides (elbow, wrist, knee); a branch joint (shoulder, hip,
# neck) meets the torso, where a plane cuts the torso instead -> its ring is the skin-weight border (next step)
R = [r for r in R_ALL if r[0].split()[-1] in ('elbow', 'wrist', 'knee') and all(x is None or x in P for x in r[1:])]
m = trimesh.load(src, process=False); m = trimesh.Trimesh(m.vertices, m.faces, process=True)
# the OBJ keeps 6 decimals, so two voxel-surface points closer than that become one after the weld and a tiny triangle
# turns into a zero-area face; drop those (the same cleanup every cut below does), also when there is no ring to cut
m.update_faces(m.nondegenerate_faces()); m.remove_unreferenced_vertices()
size = np.linalg.norm(m.extents); EPS = 1e-7 * size
planes = []
for name, j, up, down in R:
    o = P[j]; a = unit(P[down] - o)
    if up is not None: a = unit(unit(o - P[up]) + a)       # bisector at a bent joint
    planes.append((name, o, a))
    # points within EPS of the plane are put exactly on it first (as Blender's bisect threshold): a cut a hair
    # away from an existing point leaves micro-triangles that branch the ring
    V = m.vertices.copy(); dd = (V - o) @ a; near = np.abs(dd) < 1e-6 * size; V[near] -= dd[near][:, None] * a
    m = trimesh.Trimesh(V, m.faces, process=False)
    va, fa = trimesh.intersections.slice_faces_plane(m.vertices, m.faces, a, o)[:2]
    vb, fb = trimesh.intersections.slice_faces_plane(m.vertices, m.faces, -a, o)[:2]
    m = trimesh.Trimesh(np.vstack([va, vb]), np.vstack([fa, fb + len(va)]), process=False); m.merge_vertices(digits_vertex=9)
    m.update_faces(m.nondegenerate_faces()); m.remove_unreferenced_vertices()
print('after cuts: faces', len(m.faces), 'watertight', m.is_watertight)
E = m.edges_unique; ring_edges = {}
for name, o, a in planes:
    d = (m.vertices - o) @ a; on = np.abs(d) < 1e-6 * size
    cand = E[on[E[:, 0]] & on[E[:, 1]]]
    adj = collections.defaultdict(list)
    for u, v in cand: adj[u].append(v); adj[v].append(u)
    # orthonormal frame in the plane for the winding test
    t1 = unit(np.cross(a, [1, 0, 0] if abs(a[0]) < 0.9 else [0, 1, 0])); t2 = np.cross(a, t1)
    seen = set(); best = None
    for s in adj:
        if s in seen: continue
        comp = []; st = [s]; seen.add(s)
        while st:
            x = st.pop(); comp.append(x)
            for y in adj[x]:
                if y not in seen: seen.add(y); st.append(y)
        cs = set(comp); edges = [(u, v) for u, v in cand if u in cs]
        if any(len(adj[x]) != 2 for x in comp): continue       # not a simple closed loop
        # winding number of the loop about the pivot
        q = m.vertices[comp] - o; ang = np.arctan2(q @ t2, q @ t1)
        order = [comp[0]]; prev = None
        while True:
            nx = [y for y in adj[order[-1]] if y != prev][0]
            if nx == order[0]: break
            prev = order[-1]; order.append(nx)
        q = m.vertices[order] - o; th = np.unwrap(np.arctan2(q @ t2, q @ t1)); wind = round((th[-1] - th[0] + np.angle(np.exp(1j * (np.arctan2(q[0] @ t2, q[0] @ t1) - np.arctan2(q[-1] @ t2, q[-1] @ t1))))) / (2 * np.pi))
        per = np.linalg.norm(np.diff(m.vertices[order + [order[0]]], axis=0), axis=1).sum()
        if wind != 0 and (best is None or per < best[0]): best = (per, edges)
    if best: ring_edges[name] = best[1]; print(f'{name:11s} ring: {len(best[1])} edges, length {best[0]:.3f}')
    else: print(f'{name:11s} NO ring around the pivot')
m.export(out_obj)
# sharp file: one line per ring edge: convex flag, face, edge-in-face (edge k = corner k -> k+1)
fe = {}
for fi, f in enumerate(m.faces):
    for k in range(3): fe.setdefault((min(f[k], f[(k+1) % 3]), max(f[k], f[(k+1) % 3])), (fi, k))
lines = [f'1,{fe[(min(u, v), max(u, v))][0]},{fe[(min(u, v), max(u, v))][1]}' for es in ring_edges.values() for u, v in es]
open(out_sharp, 'w').write(f'{len(lines)}\n' + '\n'.join(lines) + '\n')
np.save(out_rings, np.array([m.vertices[list({x for e in es for x in e})].mean(0) for es in ring_edges.values()]))
