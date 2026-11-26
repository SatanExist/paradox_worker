# rig.glb -> <out>/mesh.obj (rest pose, glTF Y-up coords), segs.txt (bone head/tail), parents.txt, bones.txt (dominant
# skin bone per vertex). blender -b -P prep_model.py -- rig.glb outdir
import bpy, sys, os
a = sys.argv[sys.argv.index('--') + 1:]; rig, out = a[0], a[1]; os.makedirs(out, exist_ok=True)
bpy.ops.wm.read_factory_settings(use_empty=True); bpy.ops.import_scene.gltf(filepath=rig)
arm = next(o for o in bpy.context.scene.objects if o.type == 'ARMATURE'); M = arm.matrix_world
src = [o for o in bpy.context.scene.objects if o.type == 'MESH' and any(m.type == 'ARMATURE' for m in o.modifiers)]
with open(f'{out}/segs.txt', 'w') as f:
    for b in arm.data.bones:
        h = M @ b.head_local; t = M @ b.tail_local; f.write(f'{b.name} {h.x:.5f} {h.z:.5f} {-h.y:.5f} {t.x:.5f} {t.z:.5f} {-t.y:.5f}\n')
open(f'{out}/parents.txt', 'w').write(''.join(f'{b.name} {b.parent.name if b.parent else "-"}\n' for b in arm.data.bones))
V = []; F = []; B = []
for o in src:
    me = o.data; Mo = o.matrix_world; names = [g.name for g in o.vertex_groups]; base = len(V)
    for v in me.vertices:
        p = Mo @ v.co; V.append((p.x, p.z, -p.y)); g = max(v.groups, key=lambda x: x.weight, default=None); B.append(names[g.group] if g else '-')
    for p in me.polygons:
        vs = list(p.vertices); F += [(base + vs[0], base + vs[i], base + vs[i + 1]) for i in range(1, len(vs) - 1)]
with open(f'{out}/mesh.obj', 'w') as f:
    f.write(''.join(f'v {x:.6f} {y:.6f} {z:.6f}\n' for x, y, z in V)); f.write(''.join(f'f {a+1} {b+1} {c+1}\n' for a, b, c in F))
with open(f'{out}/bones.txt', 'w') as f: f.write(''.join(f'{x:.6f} {y:.6f} {z:.6f} {b}\n' for (x, y, z), b in zip(V, B)))
print('PREP OK', len(src), 'meshes', len(V), 'verts', len(F), 'tris', len(arm.data.bones), 'bones')
