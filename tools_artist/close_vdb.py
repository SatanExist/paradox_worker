# Morphological closing on the signed distance field (= Houdini VDB Reshape SDF "Close": expand by r, then shrink
# by r), with OpenVDB inside Blender. Writes the original SDF S and the closed SDF C on one dense grid (OBJ coords).
# blender -b -P close_vdb.py -- in.obj out.npz voxel r
import sys, numpy as np, openvdb as vdb
a = sys.argv[sys.argv.index('--') + 1:]; src, out, h, r = a[0], a[1], float(a[2]), float(a[3])
V = []; F = []
for l in open(src):
    if l.startswith('v '): V.append([float(x) for x in l.split()[1:4]])
    elif l.startswith('f '):
        f = [int(t.split('/')[0]) - 1 for t in l.split()[1:]]; F += [[f[0], f[i], f[i + 1]] for i in range(1, len(f) - 1)]
V = np.array(V, np.float32); F = np.array(F, np.int32)
# weld exact duplicates (exported meshes are often split per face/UV seam): the level set needs shared edges to
# tell inside from outside
V, inv = np.unique(V, axis=0, return_inverse=True); F = inv.reshape(-1)[F].astype(np.int32)
xf = vdb.createLinearTransform(voxelSize=h); band = r / h + 3
S = vdb.FloatGrid.createLevelSetFromPolygons(V, triangles=F, transform=xf, halfWidth=band)
pts, tris, quads = S.convertToPolygons(isovalue=r, adaptivity=0.0)          # dilated surface (exact: S - r)
D = vdb.FloatGrid.createLevelSetFromPolygons(pts, triangles=tris, quads=quads, transform=xf, halfWidth=band)
lo, hi = D.evalActiveVoxelBoundingBox(); lo = np.array(lo) - 2; hi = np.array(hi) + 2; shp = tuple(hi - lo + 1)
As = np.zeros(shp, np.float32); Ad = np.zeros(shp, np.float32)
S.copyToArray(As, ijk=tuple(int(x) for x in lo)); D.copyToArray(Ad, ijk=tuple(int(x) for x in lo))
np.savez(out, S=As, C=Ad + r, lo=lo, h=h, r=r)                                  # eroded by r: C = SDF(D) + r
print('CLOSE_VDB OK grid', shp, 'faces in', len(F))
