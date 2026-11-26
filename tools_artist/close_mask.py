# Part-aware closing: fill only the crevices whose both sides move together in the rig.
# Filler = closed minus original (C<0, S>0). Each connected filler piece is kept only if all body surface it
# touches belongs to one bone or to bones that are parent/child (one skin anyway: belt on hips/spine, pouch on
# hips). A piece touching parts that move apart (forearm vs torso, leg vs leg, arm vs chest at the armpit) is
# left open, so closing never glues limbs. Surface out: marching cubes of min(S, C) where kept, else S.
# python close_mask.py sdf.npz op.obj bones.txt parents.txt out.obj
import sys, time, collections, numpy as np, trimesh
from scipy import ndimage
from scipy.spatial import cKDTree
from skimage.measure import marching_cubes
z = np.load(sys.argv[1]); S, C, lo, h = z['S'], z['C'], z['lo'], float(z['h'])
GEO = sys.argv[3].startswith('geo:')   # part labels: geo:<geolabel.npz> (distance inside the body) or rig weights bones.txt
if GEO: g = np.load(sys.argv[3][4:]); GL, GN = g['lab'], g['names']
else: Wb = [l.split() for l in open(sys.argv[3])]; BV = np.array([[float(x) for x in w[:3]] for w in Wb]); BN = np.array([w[3] for w in Wb])
par = dict(l.split() for l in open(sys.argv[4]) if l.strip())
def together(a, b): return a == b or par.get(a) == b or par.get(b) == a
t = time.time()
fill = (C < 0) & (S > 0)
lab, n = ndimage.label(fill, structure=ndimage.generate_binary_structure(3, 3))
sizes = np.bincount(lab.ravel())
# per filler voxel: the bones of all body surface within the closing reach (r + one voxel). A voxel is filled only
# if those bones all move together (same bone or parent/child); otherwise it would bridge parts that move apart.
r = float(z['r'])
shell = (S <= 0) & ndimage.binary_dilation(S > 0, structure=ndimage.generate_binary_structure(3, 1))
sp = (np.argwhere(shell) + lo) * h
sb = GN[GL[shell]] if GEO else BN[cKDTree(BV).query(sp)[1]]; names = sorted(set(sb)); bid = {x: i for i, x in enumerate(names)}; sbi = np.array([bid[x] for x in sb])
T = np.array([[together(x, y) for y in names] for x in names])
fv = np.argwhere(fill); near = cKDTree(sp).query_ball_point((fv + lo) * h, r + h, workers=-1)
okv = np.array([T[np.ix_(u, u)].all() if len(u := np.unique(sbi[q])) else True for q in near])
keepv = np.zeros(fill.shape, bool); keepv[tuple(fv[okv].T)] = True
rejv = np.zeros(fill.shape, bool); rejv[tuple(fv[~okv].T)] = True
print(f'filler voxels {len(fv)}: filled {okv.sum()}, left open {(~okv).sum()}')
pairs = collections.Counter()
for q, ok in zip(near, okv):
    if ok: continue
    u = sorted(set(sb[q])); pairs.update(f'{x}|{y}' for i, x in enumerate(u) for y in u[i + 1:] if not together(x, y))
for k, c in pairs.most_common(10): print('  open across', k, c)
M = ndimage.binary_dilation(keepv, iterations=2) & ~rejv
Fld = np.where(M, np.minimum(S, C), S)
v, f, _, _ = marching_cubes(Fld, 0.0)
v = (v + lo) * h
m = trimesh.Trimesh(v, f, process=True)
if m.volume < 0: m.invert()                            # outward normals
parts = m.split(only_watertight=False); m = max(parts, key=lambda p: len(p.faces))
print('closed surface faces', len(m.faces), 'watertight', m.is_watertight, 'volume>0', m.volume > 0, f'{time.time() - t:.0f}s')
m.export(sys.argv[5])
