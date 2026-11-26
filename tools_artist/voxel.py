# blender -b -P voxel.py -- in.obj out.obj voxel_size : OpenVDB voxel remesh (as ZBrush DynaMesh before ZRemesher):
# one clean closed surface, folds and self-intersections gone. Axes kept as in the file (Y-up both ways).
import bpy, sys
a=sys.argv[sys.argv.index('--')+1:]
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.wm.obj_import(filepath=a[0], forward_axis='NEGATIVE_Z', up_axis='Y')
o=[o for o in bpy.context.scene.objects if o.type=='MESH'][0]
m=o.modifiers.new('v','REMESH'); m.mode='VOXEL'; m.voxel_size=float(a[2]); m.adaptivity=0; m.use_smooth_shade=False
bpy.context.view_layer.objects.active=o; o.select_set(True); bpy.ops.object.modifier_apply(modifier='v')
print('VOXEL faces', len(o.data.polygons))
bpy.ops.wm.obj_export(filepath=a[1], export_selected_objects=True, forward_axis='NEGATIVE_Z', up_axis='Y', export_materials=False, export_uv=False, export_normals=False, export_triangulated_mesh=True)
