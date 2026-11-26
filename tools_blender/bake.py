"""Bake a heavy model's look onto its light game version, in Blender (headless).

  blender -b --factory-startup -P tools_blender/bake.py -- <high.glb> <low.glb> <out dir> '{"size":2048}'

The light version gets new UVs of its own (its cut ignored the old seams) and textures baked from the
heavy one, ray by ray: base colour, roughness, metalness and a tangent normal map that carries the shape
the cut took away. Writes the maps (PNG) and the light model's triangle corners with their new UVs and
normals into <out dir>, for tools_node/graft.mjs to put into the light model. Same files and settings
give the same pixels: Cycles on the CPU with a fixed seed and sample count, and the normal map turned into
tangent space against tools_node/tangents.mjs (node on the PATH; "tangents" in the settings says where it is).
Prints a JSON line on stdout.
"""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time

import bmesh
import bpy
import numpy as np
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:]
HIGH, LOW, OUT = argv[:3]
PARAMS = json.loads(argv[3]) if len(argv) > 3 else {}
# "auto": the size the original's own texture calls for, worked out once the light model has its UVs (below).
AUTO_SIZE = PARAMS.get("size") == "auto"
SIZE_CAP = int(PARAMS.get("sizeCap", 4096))
SIZE = 2048 if AUTO_SIZE else int(PARAMS.get("size", 2048))
# A model coloured by its materials alone, no textures: only the normal map is baked, the materials stay.
# Baked into one atlas, BrainStem's 59 flat colours came out 86% of the picture off.
NORMAL_ONLY = bool(PARAMS.get("normalOnly"))
# Rays per texel for the colour, metal-roughness and glow maps (EMIT passes: no light, only the heavy
# surface's own texture read where the ray lands). 8 only spread each texel's ray over its own small square,
# a little smoothing the texture already has: at 1 the colour came out 49 dB off 8 (mean 0.35/255), metal-
# roughness 61 dB, the judge the same (mech 2.16/2.17, scorpion 5.76/5.78, dog 0.94/0.94), the same to the
# eye side by side and blinking, and each such pass about 2.5x faster (mech 32 -> 12.5 s; the whole bake
# 132 -> ~97 s). Repeats stay byte-same (2026-11-22). The normal and height passes use 1 already.
SAMPLES = int(PARAMS.get("samples", 1))
# How far rays look for the heavy surface, as a share of the model's size: they start this far out and
# look as far in. At 2% rays from the Rodin pump's wall met the hose hanging in front of it first and drew
# the hose onto the wall, and a groove's walls drew each other; at 0.5% the pump came out clean (2.62 ->
# 1.89% noticeable) and mech, drill and watch closer too (6.79 -> 6.51, 1.84 -> 1.80, 4.92 -> 4.70).
# A cage per corner, pushed out as far as the heavy surface lay near it, cleaned the pump as well but
# took mech to 13.11% whatever its cap (2026-10-29).
REACH = float(PARAMS.get("reach", 0.005))
# Baked this many times bigger, then shrunk: new UVs spend the texture less thriftily than the
# generator's own, and fine engraving came out noisy at the final size.
SUPER = int(PARAMS.get("supersample", 1))
# The normal map is baked this many times bigger, then shrunk: each texel meets the heavy surface at one point,
# so a thin groove's edge came out in steps of texels (mech, knight). At 2 most steps go; 4 is a little cleaner still,
# but the bake holds about 190 bytes a texel: 15-16 GB, with the other maps at the final size or not. So it is baked
# in four parts: the pistol's peak 3.3 -> 1.3 GB, the watch's 4.7 -> 3.8 (the rest is the model), for 1-7 s, with no
# line at the joins and the same look and light. Look and light stay level (2026-11-04). More samples give the
# normal map nothing: rays pick each texel's point once, and at 1 the pass takes half as long (mech 13.5 -> 6.7 s)
# with no more noise and the same to the eye.
NORMAL_SUPER = int(PARAMS.get("normalSuper", 2))
NORMAL_SAMPLES = 1
BAKE = SIZE * SUPER
# Islands lie GAP texels apart, so one island's edge doesn't take its neighbour's colour, and the bake paints
# MARGIN texels past their edges, so mip-maps don't bleed the background in. The gap is per island and
# thousands of islands pay it: on the pump at 10k, 1 texel left 59% of the texture to the model, 2 left
# 54%, 4 left 49% (none: 63%). smart_project's own margin (32 px a side at 2048) left it 1-16%.
GAP = max(1, BAKE // 2048)
# fill (the far LOD levels, 1024 px and under): paint far past the edges, so the empty texture between islands takes
# their colour. With 2 texels the spider's 1250-triangle level at 512 px showed black and white specks and the 625 one
# black streaks where mip-maps pulled the background in; 64 took both away (8.0 -> 7.31% at 96 px) and made the
# file smaller (0.71 -> 0.50 MB): flat colour packs tighter (2026-11-11).
MARGIN = 64 if PARAMS.get("fill") else max(2, BAKE // 256)

t0 = time.time()
bpy.ops.wm.read_factory_settings(use_empty=True)


def imported(path):
    before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath=path)
    # Meshes of the model only: for a rigged model the importer adds a sphere to draw the bones with, in a
    # collection it keeps out of renders (glTF_not_exported).
    return [o for o in bpy.data.objects if o not in before and o.type == "MESH" and o.data.polygons
            and not o.hide_render and not any(c.hide_render for c in o.users_collection)]


high = imported(HIGH)
# game.mjs stood the light one on the floor: move the heavy one the same way (glTF's Y up is Blender's Z).
sx, sy, sz = PARAMS.get("shift", [0, 0, 0])
for o in bpy.data.objects:
    if o.parent is None:
        o.location += Vector((sx, -sz, sy))
bpy.context.view_layer.update()
low = imported(LOW)
if not high or not low:
    raise SystemExit("no meshes to bake")

# Morphing models are baked as they stand at rest, shape keys off. Rigged ones come here without their skin (tools_ops._without_skin).
for o in high + low:
    o.show_only_shape_key = bool(o.data.shape_keys)
    o.active_shape_key_index = 0
bpy.context.view_layer.update()

corners = [o.matrix_world @ Vector(c) for o in high for c in o.bound_box]
extent = max(max(c[i] for c in corners) - min(c[i] for c in corners) for i in range(3)) or 1.0

scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = SAMPLES
scene.cycles.seed = 0
scene.cycles.use_denoising = False
bake = scene.render.bake
bake.use_selected_to_active = True
bake.use_cage = False
bake.cage_extrusion = REACH * extent
bake.max_ray_distance = 2 * REACH * extent
bake.margin = MARGIN
bake.margin_type = "EXTEND"

# The light version: smooth normals from its own shape (what the normal map is measured against),
# new UVs shared by all its parts, old UVs gone.
bpy.ops.object.select_all(action="DESELECT")
for o in low:
    o.select_set(True)
    bpy.context.view_layer.objects.active = o
    o.data.shade_smooth()
    if o.data.has_custom_normals:
        bpy.context.view_layer.objects.active = o
        bpy.ops.mesh.customdata_custom_splitnormals_clear()
    for layer in list(o.data.uv_layers):
        o.data.uv_layers.remove(layer)
    o.data.uv_layers.new(name="UVMap")
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
# Edges sharper than SHARP degrees stay sharp, and no texture island crosses one: the mesh is split apart there
# before the unwrap, as artists split UVs at hard edges. Crossed by an island, the normal map has to jump along a
# slanted line, which it draws in steps of texels: the white dashes on the snowman and the dragon (2026-11-04).
# Marked as seams instead, the packer ignores them. The computer's panels stay crisp: at 200k it shaded 1.94 ->
# 1.78% off and creases 1.06 -> 0.58% with sharp edges, against smooth ones.
# 60, not 45: split at 45, shallow folds came out as white slashes and wedges, on the skeleton's skull, the
# computer's screen and the snowman's scarf; at 60 they go and hard panels stay hard. Look on 16 models: truck 5.23 ->
# 4.75, statue 3.92 -> 3.71, computer 4.11 -> 3.99, pistol 1.08 -> 1.13, crown 26.36 -> 26.53, the rest within 0.04 (2026-11-05).
SHARP = float(PARAMS.get("sharp", 60))
if SHARP:
    bpy.ops.mesh.select_mode(type="EDGE")
    bpy.ops.mesh.select_all(action="DESELECT")
    bpy.ops.mesh.edges_select_sharp(sharpness=math.radians(SHARP))
    bpy.ops.mesh.mark_sharp()
    bpy.ops.mesh.edge_split(type="EDGE")
    bpy.ops.mesh.select_mode(type="FACE")
    bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.0, area_weight=0.0, correct_aspect=True, scale_to_bounds=False)


def overlapping():
    """Select the faces whose UVs lie over others' (the selection shared with the mesh), and count them.
    Slivers of next to no area are left out: projected on their own they came out as needles that took
    room on the texture from everything else."""
    bpy.context.scene.tool_settings.use_uv_select_sync = True
    bpy.ops.mesh.select_all(action="DESELECT")
    bpy.ops.uv.select_overlap()
    count = 0
    for o in low:
        mesh = bmesh.from_edit_mesh(o.data)
        for f in mesh.faces:
            if f.select and f.calc_area() < 1e-6 * extent**2:
                f.select_set(False)
            count += f.select
        bmesh.update_edit_mesh(o.data)
    return count


# Projected flat, a fold of the light surface lands on itself: where the cut joined the pump's thin spout
# to the wall behind it at 10k, spout and wall shared texels and the wall, baked last, drew dark streaks
# down the spout. Faces lying over others are projected again on their own, once, at a narrower angle: a
# second round met only slivers of no area, which came out as needles across the whole texture.
overlapped = [overlapping()]
if overlapped[0]:
    bpy.ops.uv.smart_project(angle_limit=math.radians(45), island_margin=0.0, area_weight=0.0, correct_aspect=True, scale_to_bounds=False)
# The packer moves selected UVs only, and smart_project leaves none selected: until 2026-10-29 it moved
# nothing and the islands touched.
bpy.context.scene.tool_settings.use_uv_select_sync = False
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.select_all(action="SELECT")
# smart_project spreads what it projects over the whole square: projected again on their own, the pump's
# 104 overlapping faces (1.4% of its surface) came out as big as all the rest and took 43% of the texels.
bpy.ops.uv.average_islands_scale()
# Quarter turns only: turned any way, lettering ran across the texel grid (the pump 2.48% noticeable, 1.61 so).
bpy.ops.uv.pack_islands(rotate=True, rotate_method="CARDINAL", scale=True, margin_method="FRACTION", margin=GAP / BAKE, shape_method="CONCAVE")
overlapped.append(overlapping())
bpy.ops.object.mode_set(mode="OBJECT")


# Texture size from the original's texture (size "auto"). The bake can't make colour detail the original's texture
# doesn't hold, and it shouldn't drop what it holds: so the new texture gets as many texels per square metre of surface
# as the original's has (texel density, as artists set it; here measured, not picked). Original: each triangle's UV
# area times its material's base colour image, over its surface. New: the same density over the light model's surface,
# spread over the share of the square its packed islands fill. Rounded up to a power of two (mip-maps and the 4x4
# compression blocks want one), at most sizeCap. The islands were packed for 2048: their gap is a share of the square
# (1/2048 at 2048 and over), so only a smaller size packs again, with its own one-texel gap.
def _image_texels(material):
    """Texels of the image feeding a material's base colour (0 when none)."""
    node = next((n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if material and material.use_nodes else None
    seen = set()
    todo = [l.from_node for l in node.inputs["Base Color"].links] if node else []
    while todo:
        n = todo.pop()
        if n in seen:
            continue
        seen.add(n)
        if n.type == "TEX_IMAGE" and n.image and n.image.size[0]:
            return float(n.image.size[0] * n.image.size[1])
        todo += [l.from_node for i in n.inputs for l in i.links]
    return 0.0


def _surface(objs):
    """(world surface area, texels the UVs cover by each face's base colour image, triangles) of objs."""
    area = texels = 0.0
    tris = 0
    for o in objs:
        m = o.data
        m.calc_loop_triangles()
        n = len(m.loop_triangles)
        if not n:
            continue
        vi = np.empty(n * 3, dtype=np.int64)
        m.loop_triangles.foreach_get("vertices", vi)
        li = np.empty(n * 3, dtype=np.int64)
        m.loop_triangles.foreach_get("loops", li)
        mi = np.empty(n, dtype=np.int64)
        m.loop_triangles.foreach_get("material_index", mi)
        co = np.empty(len(m.vertices) * 3)
        m.vertices.foreach_get("co", co)
        p = (co.reshape(-1, 3) @ np.array(o.matrix_world)[:3, :3].T)[vi].reshape(-1, 3, 3)
        area += float(np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1).sum()) / 2
        tris += n
        if m.uv_layers.active and m.materials:
            uv = np.empty(len(m.loops) * 2)
            m.uv_layers.active.data.foreach_get("uv", uv)
            t = uv.reshape(-1, 2)[li].reshape(-1, 3, 2)
            e1, e2 = t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]
            px = np.array([_image_texels(mat) for mat in m.materials])
            texels += float((np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) / 2 * px[mi.clip(0, len(px) - 1)]).sum())
    return area, texels, tris


size_pick = None
if AUTO_SIZE:
    high_area, high_texels, high_tris = _surface(high)
    low_area, _, _ = _surface(low)
    fill = 0.0
    for o in low:
        uv = np.empty(len(o.data.loops) * 2)
        o.data.uv_layers.active.data.foreach_get("uv", uv)
        o.data.calc_loop_triangles()
        li = np.empty(len(o.data.loop_triangles) * 3, dtype=np.int64)
        o.data.loop_triangles.foreach_get("loops", li)
        t = uv.reshape(-1, 2)[li].reshape(-1, 3, 2)
        e1, e2 = t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]
        fill += float(np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]).sum()) / 2
    if high_texels > 0 and high_area > 0 and low_area > 0 and fill > 0:
        density = high_texels / high_area  # texels per square unit
        need = math.sqrt(density * low_area / fill)
        SIZE = int(min(SIZE_CAP, max(4, 2 ** math.ceil(math.log2(need)))))
        size_pick = {"needPx": round(need), "size": SIZE, "fill": round(fill, 4),
                     "originalTexelsPerUnit": round(math.sqrt(density), 2),
                     "triangleDensityPerUnit": round(math.sqrt(high_tris / high_area), 2)}
    BAKE = SIZE * SUPER
    GAP = max(1, BAKE // 2048)
    MARGIN = 64 if PARAMS.get("fill") else max(2, BAKE // 256)
    bake.margin = MARGIN
    if BAKE < 2048:
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.uv.select_all(action="SELECT")
        bpy.ops.uv.pack_islands(rotate=True, rotate_method="CARDINAL", scale=True, margin_method="FRACTION", margin=GAP / BAKE, shape_method="CONCAVE")
        bpy.ops.object.mode_set(mode="OBJECT")
# Each corner's normal leans towards its bigger faces, so long thin triangles don't bend the shading of the big ones
# beside them, which the normal map then has to undo. Light and look level or closer on nearly all (statue look 4.14 ->
# 3.92, pistol 1.09 -> 1.08), files up to 1.5% lighter, no extra time (2026-11-05). A mesh with shape keys can't apply
# a modifier, so it keeps the plain smooth normals.
for o in low:
    if not o.data.shape_keys:
        bpy.context.view_layer.objects.active = o
        weighted = o.modifiers.new("weighted", "WEIGHTED_NORMAL")
        weighted.keep_sharp = True
        weighted.mode = "FACE_AREA"
        weighted.weight = 50
        bpy.ops.object.modifier_apply(modifier=weighted.name)

# The normal map is baked against tangents of our own (synced tangents, as Marmoset and Substance bake): Blender's own
# MikkTSpace runs on many threads and came out a hair different each call (~1e-7 on 3-5 % of the mech's corners), so a
# rerun now and then turned a texel or four the other way, by one step (mech, dog). tools_node/tangents.mjs is the
# MikkTSpace graft.mjs writes into the file, on one thread: the same numbers every time. Blender bakes the normals in
# object space and they are turned into tangent space below, as Blender's bake does it (bake.cc,
# RE_bake_normal_world_to_tangent). 18 of 18 mech bakes came out the same (Blender's way: 11 of 12), the maps as
# Blender's inside the islands to one step, look the same on mech, scorpion and dog, ~10 s more a bake (2026-11-21).
TANGENTS = PARAMS.get("tangents") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools_node", "tangents.mjs")
corner_normals, corner_tangents = [], []
triangles_before = 0
for o in low:
    mesh = o.data
    n = len(mesh.loops)
    starts = np.empty(len(mesh.polygons), dtype=np.int64)
    mesh.polygons.foreach_get("loop_start", starts)
    if n != 3 * len(mesh.polygons) or not np.array_equal(starts, 3 * np.arange(len(mesh.polygons))):
        raise SystemExit("the light model came in with faces that aren't triangles")
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", co)
    loop_vertex = np.empty(n, dtype=np.int64)
    mesh.loops.foreach_get("vertex_index", loop_vertex)
    normals = np.empty(n * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get("vector", normals)
    uv = np.empty(n * 2, dtype=np.float32)
    mesh.uv_layers.active.data.foreach_get("uv", uv)
    work = tempfile.mkdtemp(prefix="tangents-")
    try:
        np.hstack([co.reshape(-1, 3)[loop_vertex], normals.reshape(-1, 3), uv.reshape(-1, 2)]).tofile(os.path.join(work, "in.f32"))
        subprocess.run([shutil.which("node") or "node", TANGENTS, os.path.join(work, "in.f32"), os.path.join(work, "out.f32")],
                       check=True, capture_output=True, timeout=600)
        corner_tangents.append(np.fromfile(os.path.join(work, "out.f32"), dtype=np.float32).reshape(-1, 4).astype(np.float64))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    corner_normals.append(normals.reshape(-1, 3).astype(np.float64))
    # Which triangle (counted from 1, 0 = none) and where in it each texel lies: Blender bakes these as the light model's
    # own light (where() below), texel for texel as it bakes the normals.
    mesh.attributes.new("bake_triangle", "FLOAT", "FACE").data.foreach_set(
        "value", (np.arange(len(mesh.polygons)) + triangles_before + 1).astype(np.float32))
    mesh.attributes.new("bake_corner", "FLOAT_VECTOR", "CORNER").data.foreach_set(
        "vector", np.tile(np.eye(3, dtype=np.float32), (len(mesh.polygons), 1)).ravel())
    triangles_before += len(mesh.polygons)
corner_normals, corner_tangents = np.vstack(corner_normals), np.vstack(corner_tangents)


def image(name, colour, size=None):
    img = bpy.data.images.new(name, size or BAKE, size or BAKE, alpha=False, float_buffer=False)
    img.colorspace_settings.name = "sRGB" if colour else "Non-Color"
    return img


# Every light part gets one material whose active node is the image being baked into. Baked onto itself, it gives off
# (corner 0's share, corner 1's share, triangle) at each texel, or a picture laid on by its UVs (show).
target = bpy.data.materials.new("baked")
target.use_nodes = True
nodes = target.node_tree.nodes
links = target.node_tree.links
slot = nodes.new("ShaderNodeTexImage")
corner_share = nodes.new("ShaderNodeAttribute")
corner_share.attribute_name = "bake_corner"
which_triangle = nodes.new("ShaderNodeAttribute")
which_triangle.attribute_name = "bake_triangle"
split = nodes.new("ShaderNodeSeparateXYZ")
where_light = nodes.new("ShaderNodeCombineXYZ")
glow = nodes.new("ShaderNodeEmission")
shown = nodes.new("ShaderNodeTexImage")
shown.interpolation = "Closest"  # texel for texel
shown.extension = "EXTEND"
surface = next((n for n in nodes if n.type == "OUTPUT_MATERIAL"), None) or nodes.new("ShaderNodeOutputMaterial")
links.new(corner_share.outputs["Vector"], split.inputs[0])
links.new(split.outputs["X"], where_light.inputs["X"])
links.new(split.outputs["Y"], where_light.inputs["Y"])
links.new(which_triangle.outputs["Fac"], where_light.inputs["Z"])
links.new(where_light.outputs[0], glow.inputs["Color"])
glow.inputs["Strength"].default_value = 1.0
for link in list(surface.inputs["Surface"].links):
    links.remove(link)
links.new(glow.outputs[0], surface.inputs["Surface"])
nodes.active = slot
for o in low:
    o.data.materials.clear()
    o.data.materials.append(target)


def principled(material):
    return next((n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if material and material.use_nodes else None


def run(kind, img, margin=None, **extra):
    slot.image = img
    margin = MARGIN * img.size[0] // BAKE if margin is None else margin
    bpy.ops.object.select_all(action="DESELECT")
    for o in high:
        o.select_set(True)
    for i, o in enumerate(low):
        o.select_set(True)
        bpy.context.view_layer.objects.active = o
        bpy.ops.object.bake(type=kind, use_clear=(i == 0), margin=margin, **extra)
        o.select_set(False)


def float_image(name, size):
    img = bpy.data.images.new(name, size, size, alpha=True, float_buffer=True)
    img.colorspace_settings.name = "Non-Color"
    return img


def run_self(img, margin, show=None):
    """The light model baked onto itself, the heavy one out of the way: where in which triangle each texel lies, or
    (show) that picture laid back on, for Blender's margin around the islands."""
    slot.image = img
    if show is not None:
        shown.image = show
        links.new(shown.outputs["Color"], glow.inputs["Color"])
    for o in high:
        o.hide_render = True
    try:
        bpy.ops.object.select_all(action="DESELECT")
        for i, o in enumerate(low):
            o.select_set(True)
            bpy.context.view_layer.objects.active = o
            bpy.ops.object.bake(type="EMIT", use_selected_to_active=False, use_clear=(i == 0), margin=margin)
            o.select_set(False)
    finally:
        for o in high:
            o.hide_render = False
        if show is not None:
            links.new(where_light.outputs[0], glow.inputs["Color"])
            shown.image = None


def to_tangent(normal, where):
    """Object-space normals (0..1, as baked) into tangent space against our corner normals and tangents, texel by
    texel, as bake.cc does: tangent and normal interpolated (not renormalised), bitangent = sign * normal x tangent,
    that matrix inverted, the result normalised and stored with Blender's 1e-5 lean towards 128. Alpha 1 where a
    triangle lies, 0 elsewhere."""
    out = np.empty(normal.shape, dtype=np.float32)
    out[...] = (0.5, 0.5, 1.0, 0.0)
    triangle = np.rint(where[..., 2]).astype(np.int64)
    on = (triangle >= 1) & (triangle <= len(corner_normals) // 3)
    out[on, 3] = 1.0
    # A texel whose ray met nothing Blender leaves out of the bake for its margin to fill from the neighbours (here in
    # object space, before the turn); left out of that too, it stays flat, as Blender clears a normal map.
    use = on & (normal[..., 3] > 0.5)
    first = 3 * (triangle[use] - 1)
    w0, w1 = where[..., 0][use].astype(np.float64), where[..., 1][use].astype(np.float64)
    w = np.stack([w0, w1, 1.0 - w0 - w1], -1)[..., None]
    corners = first[:, None] + np.arange(3)
    nn = (w * corner_normals[corners]).sum(1)
    tt = (w * corner_tangents[corners][..., :3]).sum(1)
    sign = np.where((w[..., 0] * corner_tangents[corners][..., 3]).sum(1) < 0, -1.0, 1.0)
    bb = np.cross(nn, tt) * sign[:, None]
    g = normal[use][:, :3].astype(np.float64) * 2.0 - 1.0
    # tangent * x + bitangent * y + normal * z = g, solved by the adjugate: the inverse's rows are bitangent x normal,
    # normal x tangent and tangent x bitangent over the determinant (only its sign matters, normalised after).
    v = np.stack([(np.cross(bb, nn) * g).sum(-1), (np.cross(nn, tt) * g).sum(-1), (np.cross(tt, bb) * g).sum(-1)], -1)
    v *= np.sign((tt * np.cross(bb, nn)).sum(-1))[:, None]
    v /= np.linalg.norm(v, axis=-1, keepdims=True)
    out[use, :3] = (v * 0.5 + 0.5 + 1e-5).astype(np.float32)
    return out


def bake_normal(img):
    """The tangent-space normal map into img; past the base size a quarter at a time, each part with room around it for
    the margin, cut off when put together."""
    whole = img.size[0]
    parts = 2 if whole > BAKE else 1
    part = whole // parts
    pad = MARGIN * whole // BAKE if parts > 1 else 0
    side = part + 2 * pad
    margin = pad if parts > 1 else MARGIN * whole // BAKE
    normal, where = float_image("normal_object", side), float_image("normal_where", side)
    turned, edged = float_image("normal_tangent", side), float_image("normal_edged", side)
    uvs = []
    for o in low:
        uv = np.empty(len(o.data.loops) * 2, dtype=np.float64)
        o.data.uv_layers.active.data.foreach_get("uv", uv)
        uvs.append(uv)
    done = np.empty((whole, whole, 4), dtype=np.float32)
    for y in range(parts):
        for x in range(parts):
            if parts > 1:
                for o, uv in zip(low, uvs):
                    moved = uv.copy()
                    moved[0::2] = (uv[0::2] * whole - x * part + pad) / side
                    moved[1::2] = (uv[1::2] * whole - y * part + pad) / side
                    o.data.uv_layers.active.data.foreach_set("uv", moved)
                    o.data.update()
            run("NORMAL", normal, margin=margin, normal_space="OBJECT")
            # No margin here: Blender's margin blends neighbours, and a blend of triangle numbers is none.
            run_self(where, 0)
            turned.pixels.foreach_set(to_tangent(rgba(normal), rgba(where)).ravel())
            run_self(edged, margin, show=turned)
            got = rgba(edged)
            got[(got[..., :3] == 0).all(-1)] = (0.5, 0.5, 1.0, 1.0)  # past the margin (cleared black): flat, as Blender clears
            got[..., 3] = 1.0
            done[y * part:(y + 1) * part, x * part:(x + 1) * part] = got[pad:pad + part, pad:pad + part]
    if parts > 1:
        for o, uv in zip(low, uvs):
            o.data.uv_layers.active.data.foreach_set("uv", uv)
            o.data.update()
    img.pixels.foreach_set(done.ravel())
    for i in (normal, where, turned, edged):
        bpy.data.images.remove(i)


def shine(socket_name):
    """Make the heavy model glow with one of its inputs (as it is, texture or value) and nothing else."""
    for o in high:
        for material in o.data.materials:
            p = principled(material)
            if not p:
                continue
            tree = material.node_tree
            for link in list(p.inputs["Emission Color"].links):
                tree.links.remove(link)
            given = p.inputs[socket_name]
            if given.links:
                tree.links.new(given.links[0].from_socket, p.inputs["Emission Color"])
            else:
                v = given.default_value
                p.inputs["Emission Color"].default_value = tuple(v) if hasattr(v, "__len__") else (v, v, v, 1)
            p.inputs["Emission Strength"].default_value = 1.0


def shine_packed():
    """Make the heavy model glow with glTF's metal-roughness layout (G roughness, B metalness), so one bake gives
    the texture that took two (a roughness pass, then metalness as light). Returns what to undo: the model's own
    emission is baked after this."""
    undo = []
    for o in high:
        for material in o.data.materials:
            p = principled(material)
            if not p:
                continue
            tree = material.node_tree
            colour, strength = p.inputs["Emission Color"], p.inputs["Emission Strength"]
            sources = [link.from_socket for link in colour.links]
            for link in list(colour.links):
                tree.links.remove(link)
            mix = tree.nodes.new("ShaderNodeCombineColor")
            mix.inputs["Red"].default_value = 0.0
            for socket_name, channel in (("Roughness", "Green"), ("Metallic", "Blue")):
                given = p.inputs[socket_name]
                if given.links:
                    tree.links.new(given.links[0].from_socket, mix.inputs[channel])
                else:
                    mix.inputs[channel].default_value = given.default_value
            tree.links.new(mix.outputs["Color"], colour)
            undo.append((tree, p, sources, tuple(colour.default_value), strength.default_value, mix))
            strength.default_value = 1.0
    return undo


def unshine(undo):
    for tree, p, sources, colour, strength, mix in undo:
        tree.nodes.remove(mix)
        for source in sources:
            tree.links.new(source, p.inputs["Emission Color"])
        p.inputs["Emission Color"].default_value = colour
        p.inputs["Emission Strength"].default_value = strength


def glows():
    """Whether the heavy model gives off light of its own: Rodin's models carry all their colour that way
    (black base colour, the picture in the emissive texture), and baked without it the pump came out black."""
    for o in high:
        for material in o.data.materials:
            p = principled(material)
            if p and p.inputs["Emission Strength"].default_value > 0 and (
                    p.inputs["Emission Color"].links or any(p.inputs["Emission Color"].default_value[:3])):
                return True
    return False


timings = {}
maps = {}


def set_reach(reach):
    bake.cage_extrusion = reach * extent
    bake.max_ray_distance = 2 * reach * extent


def rgba(img):
    a = np.empty(img.size[0] * img.size[1] * 4, dtype=np.float32)
    img.pixels.foreach_get(a)
    return a.reshape(img.size[1], img.size[0], 4)


def covered(size, shrink=True):
    """Texels whose centre lies on the light model's new UVs (rows from the bottom, as Blender keeps pixels), one
    texel in from the islands' edges (with shrink; without, every texel whose centre is on them)."""
    cov = np.zeros((size, size), dtype=bool)
    for o in low:
        uv = np.empty(len(o.data.loops) * 2, dtype=np.float64)
        o.data.uv_layers.active.data.foreach_get("uv", uv)
        for tri in uv.reshape(-1, 3, 2) * size - 0.5:
            x0, y0 = np.floor(tri.min(0)).astype(int).clip(0, size - 1)
            x1, y1 = np.ceil(tri.max(0)).astype(int).clip(0, size - 1)
            ys, xs = np.mgrid[y0:y1 + 1, x0:x1 + 1]
            e = [(tri[(i + 1) % 3, 0] - tri[i, 0]) * (ys - tri[i, 1]) - (tri[(i + 1) % 3, 1] - tri[i, 1]) * (xs - tri[i, 0]) for i in range(3)]
            inside = ((e[0] >= 0) & (e[1] >= 0) & (e[2] >= 0)) | ((e[0] <= 0) & (e[1] <= 0) & (e[2] <= 0))
            cov[ys[inside], xs[inside]] = True
    if not shrink:
        return cov
    inner = cov.copy()
    inner[1:] &= cov[:-1]; inner[:-1] &= cov[1:]; inner[:, 1:] &= cov[:, :-1]; inner[:, :-1] &= cov[:, 1:]
    return inner


# Where a ray met nothing within REACH, the texel stays empty in every map: black in base colour (unseen on a black
# hat), but roughness 0 and metalness 0 in the other map, so a viewer drew glossy plastic: a grey patch mirroring the
# room on the dog's matt black hat at 5k, 1134 texels, where the cut left the surface a little past the reach
# (2026-11-10). A missed texel reads exactly flat in the normal map (0.5, 0.5, 1: harmless there) and 0 in roughness:
# both together mark the misses (a met surface that flat and that glossy is rare, and baked again it reads the same),
# and every map is baked again with rays LONG_REACH times as long, taken only for those texels. Longer rays everywhere
# drew a hose onto the pump's wall (see REACH); on texels that would be empty they can only help. Blue under 0.25 is
# not a miss: those are folds whose light face turned over (32k texels on the dog), and the TILT cap below takes them.
# A model baked for its normal map alone keeps its misses: flat there, they change nothing.
LONG_REACH = float(PARAMS.get("longReach", 3))
missed = None
# Only the faces over a missed texel are baked again: Cycles works texel by texel of the image each face bakes into, so
# the others are put aside onto an image of one texel. Their shape stays, so normals and tangents stay too, and the
# missed texels come out the same as from the whole bake, all but one texel on the truck and one on the mech at 10k
# (a shade off, the same run after run: 5 of 7 trials byte for byte). The whole image again took 11 of the dog's 39 s
# with 2 texels missed; on the whole auto budget it saves 5-8 s a bake with misses, the low rungs (2026-11-10).
aside = bpy.data.materials.new("aside")
aside.use_nodes = True
aside.node_tree.nodes.active = aside_slot = aside.node_tree.nodes.new("ShaderNodeTexImage")
aside_slot.image = image("aside", False, 1)


def set_aside():
    """Faces whose UV box holds no missed texel bake into the one-texel image (the box holds every texel covered()
    gives the face)."""
    table = np.zeros((BAKE + 1, BAKE + 1), dtype=np.int64)
    table[1:, 1:] = missed.cumsum(0).cumsum(1)
    for o in low:
        uv = np.empty(len(o.data.loops) * 2, dtype=np.float64)
        o.data.uv_layers.active.data.foreach_get("uv", uv)
        tri = uv.reshape(-1, 3, 2) * BAKE - 0.5
        x0, y0 = np.floor(tri.min(1)).astype(int).clip(0, BAKE - 1).T
        x1, y1 = np.ceil(tri.max(1)).astype(int).clip(0, BAKE - 1).T
        held = table[y1 + 1, x1 + 1] - table[y0, x1 + 1] - table[y1 + 1, x0] + table[y0, x0]
        o.data.materials.append(aside)
        o.data.polygons.foreach_set("material_index", (held == 0).astype(np.int32))
        o.data.update()


def back_from_aside():
    for o in low:
        o.data.polygons.foreach_set("material_index", np.zeros(len(o.data.polygons), dtype=np.int32))
        o.data.materials.pop(index=len(o.data.materials) - 1)
        o.data.update()


def again_longer(name, img, bake_it):
    """Bake img once more with longer rays and take that for the texels the first rays missed."""
    if missed is None or not missed.any():
        return
    side = img.size[0]
    where = np.repeat(np.repeat(missed, side // missed.shape[0], axis=0), side // missed.shape[0], axis=1)
    longer = image(name + "_longer", img.colorspace_settings.name == "sRGB", side)
    set_reach(LONG_REACH * REACH)
    set_aside()
    try:
        bake_it(longer)
    finally:
        set_reach(REACH)
        back_from_aside()
    a, b = rgba(img), rgba(longer)
    a[where] = b[where]
    img.pixels.foreach_set(a.ravel())
    bpy.data.images.remove(longer)


t = time.time()
maps["normal"] = image("normal", False, BAKE * NORMAL_SUPER)
scene.cycles.samples = NORMAL_SAMPLES
bake_normal(maps["normal"])
scene.cycles.samples = SAMPLES
timings["normal"] = round(time.time() - t, 1)
missed_first = missed_left = 0


def misses():
    """Texels (at the base size) flat in the normal map and 0 in roughness."""
    n = rgba(maps["normal"])[..., :3]
    s = n.shape[0] // BAKE
    # Any of the finer normal texels flat: with all of them, the rim of the dog's patch stayed a ring of glossy dots.
    flat = (np.abs(n - (0.5, 0.5, 1.0)) < 0.6 / 255).all(-1).reshape(BAKE, s, BAKE, s).any(axis=(1, 3))
    return covered(BAKE) & flat & (rgba(maps["metallicRoughness"])[..., 1] < 0.6 / 255)


if not NORMAL_ONLY:
    t = time.time()
    # glTF keeps roughness in G and metalness in B of one texture: baked as light the heavy model gives off, in one
    # pass (a roughness pass and then metalness as light took 3.5-5 s more a bake, 2026-11-19).
    undo = shine_packed()
    maps["metallicRoughness"] = image("metallicRoughness", False)
    run("EMIT", maps["metallicRoughness"])
    missed = misses()
    missed_first = int(missed.sum())
    again_longer("metallicRoughness", maps["metallicRoughness"], lambda img: run("EMIT", img))
    unshine(undo)
    timings["metallicRoughness"] = round(time.time() - t, 1)
    t = time.time()
    scene.cycles.samples = NORMAL_SAMPLES
    again_longer("normal", maps["normal"], bake_normal)
    scene.cycles.samples = SAMPLES
    missed_left = int((missed & misses()).sum())
    timings["normalLonger"] = round(time.time() - t, 1)

# Its own glow before shine() below rewires the emission to bake the other maps.
if not NORMAL_ONLY and glows():
    t = time.time()
    maps["emissive"] = image("emissive", True)
    run("EMIT", maps["emissive"])
    again_longer("emissive", maps["emissive"], lambda img: run("EMIT", img))
    timings["emissive"] = round(time.time() - t, 1)

# Base colour is baked as light the heavy model gives off too: Cycles' diffuse colour pass is base colour x
# (1 - metalness), which turned metal parts black.
for name, socket_name, colour in [] if NORMAL_ONLY else [("baseColor", "Base Color", True)]:
    t = time.time()
    shine(socket_name)
    maps[name] = image(name, colour)
    run("EMIT", maps[name])
    again_longer(name, maps[name], lambda img: run("EMIT", img))
    timings[name] = round(time.time() - t, 1)

# The normal map tilts the light model's surface at most TILT degrees. Steeper texels are rays that met the
# side walls of a groove or a step the cut flattened: they drew white streaks and black rims along the Rodin
# computer's vents and screen bars and ragged spots on its screws, which went at 30 (light 1.78 -> 1.58%,
# creases 0.58 -> 0.28%; 45 and 60 left the black rims). The bench stayed level, the dog's wrinkles too
# (1.17%), the crown came closer (4.00 -> 3.83%); drill and watch moved 0.07 the other way (2026-10-29).
# Round parts a very light cut leaves to the map lose little: at 2k the magnum's cylinder shaded 1.68 -> 1.77%
# off, the same to the eye, and camera and watch came closer. Capping only strips up to 2 or 4 texels wide
# left most of the computer's streaks (light 1.76, 1.71%): they are broader than that.
TILT = float(PARAMS.get("tilt", 30))
steep = np.zeros(0, dtype=bool)
if TILT:
    img = maps["normal"]
    a = np.empty(img.size[0] * img.size[1] * 4, dtype=np.float32)
    img.pixels.foreach_get(a)
    a = a.reshape(-1, 4)
    v = a[:, :3] * 2 - 1
    lim = math.cos(math.radians(TILT))
    steep = v[:, 2] < lim
    xy = v[steep, :2]
    v[steep, :2] = xy * (math.sqrt(1 - lim * lim) / np.linalg.norm(xy, axis=1, keepdims=True).clip(1e-6))
    v[steep, 2] = lim
    a[:, :3] = (v + 1) / 2
    img.pixels.foreach_set(a.ravel())

# The bumps finer than a texel go into roughness. The normal map is baked NORMAL_SUPER times bigger and shrunk: the
# NORMAL_SUPER^2 normals under each final texel average to a shorter vector, and that spread of directions is lost.
# A surface whose small facets face many ways reflects a blurred highlight, so the lost spread is the roughness the
# texel lacks (Toksvig 2004); without it a bumpy glossy part sparkles and sharpens where the bumps should dull it.
# As the spread a von Mises-Fisher lobe fitted to the mean normal's length r (Han et al. 2007: kappa =
# (3r - r^3) / (1 - r^2)), added to the material's lobe: alpha^2 + 2 / kappa, alpha the Beckmann/GGX width
# (MJP's SpecularAA, GenerateMaps.hlsl, for The Order: 1886). glTF's roughness is sqrt(alpha), so roughness^4 +
# 2 / kappa, kept within glTF's range (alpha 1, roughness 1). Godot's importer caps the added part at 0.4^2 for its
# mip-maps; the source has no cap and none is taken here. The 8-bit normal map rounds each component to steps of
# 2/255: that alone spreads equal normals apart (per axis Delta^2 / 12, so 2 / kappa = (1 - 1/N) Delta^2 / 6 on
# average for N normals), which would dull every flat glossy part by up to 0.05; that much is taken off first.
# Godot's own roughness mip-maps start from this level and add the spread of the final texels: nothing counted twice.
SPREAD = bool(PARAMS.get("spread", True))
spread = None
if SPREAD and not NORMAL_ONLY and NORMAL_SUPER > 1:
    t = time.time()
    s = NORMAL_SUPER
    v = rgba(maps["normal"])[..., :3].astype(np.float64) * 2 - 1
    v /= np.linalg.norm(v, axis=-1, keepdims=True).clip(1e-12)
    r = np.linalg.norm(v.reshape(BAKE, s, BAKE, s, 3).mean(axis=(1, 3)), axis=-1).clip(0, 1)
    rounding = (1 - 1 / (s * s)) * (2 / 255) ** 2 / 6
    on = covered(BAKE, shrink=False) & (r < 1)
    rr = r[on]
    add = np.maximum(2 * (1 - rr * rr) / np.maximum(3 * rr - rr ** 3, 1e-12) - rounding, 0)
    mr = rgba(maps["metallicRoughness"])
    g = mr[..., 1][on].astype(np.float64)
    new = np.minimum(g ** 4 + add, 1.0) ** 0.25
    mr[..., 1][on] = new
    maps["metallicRoughness"].pixels.foreach_set(mr.ravel())
    moved = new - g
    spread = {"texels": int((moved > 0.5 / 255).sum()), "meanRise": round(float(moved.mean()), 5) if moved.size else 0.0,
              "seconds": round(time.time() - t, 1)}

# Height (parallax) for game engines: how far the heavy surface stands out from the light one, along the light one's
# normal, as bakers measure it (xNormal, Substance's "height from mesh"). Blender bakes no height from another object,
# so it is put together from what it bakes: where the rays that drew the normal map met the heavy surface (POSITION,
# selected to active: the same reach, so height and normal map agree), and the light surface's own point and smooth
# normal under each texel. Float images throughout; written as a 16-bit grey PNG (glTF has no place for it: the engine
# package takes it), white the light surface, black the deepest point (`low`, in the JSON). Only with "height": the other maps stay as they were.
HEIGHT = bool(PARAMS.get("height"))
height = None
if HEIGHT:
    t = time.time()

    def float_image(name, size):
        img = bpy.data.images.new(name, size, size, alpha=False, float_buffer=True)
        img.colorspace_settings.name = "Non-Color"
        return img

    def run_own(kind, img):
        """Bake the light model alone (no rays to the heavy one)."""
        slot.image = img
        bake.use_selected_to_active = False
        try:
            bpy.ops.object.select_all(action="DESELECT")
            for i, o in enumerate(low):
                o.select_set(True)
                bpy.context.view_layer.objects.active = o
                bpy.ops.object.bake(type=kind, use_clear=(i == 0), margin=MARGIN)
                o.select_set(False)
        finally:
            bake.use_selected_to_active = True

    scene.cycles.samples = NORMAL_SAMPLES
    hit = float_image("hit", BAKE)
    run("POSITION", hit)
    met = np.abs(rgba(hit)[..., :3]).sum(-1) > 0  # a miss stays cleared to black
    if not met.all():  # once more with longer rays, for the texels the first ones missed (as the other maps)
        longer = float_image("hit_longer", BAKE)
        set_reach(LONG_REACH * REACH)
        try:
            run("POSITION", longer)
        finally:
            set_reach(REACH)
        a, b = rgba(hit), rgba(longer)
        a[~met] = b[~met]
        hit.pixels.foreach_set(a.ravel())
        bpy.data.images.remove(longer)
    own = float_image("own", BAKE)
    run_own("POSITION", own)
    # the light surface's smooth normal, world space, as light it gives off (0..1)
    tree = target.node_tree
    out_node = next(n for n in tree.nodes if n.type == "OUTPUT_MATERIAL")
    was = [link.from_socket for link in out_node.inputs["Surface"].links]
    geo = tree.nodes.new("ShaderNodeNewGeometry")
    half = tree.nodes.new("ShaderNodeVectorMath")
    half.operation = "MULTIPLY_ADD"
    half.inputs[1].default_value = (0.5, 0.5, 0.5)
    half.inputs[2].default_value = (0.5, 0.5, 0.5)
    glow = tree.nodes.new("ShaderNodeEmission")
    tree.links.new(geo.outputs["Normal"], half.inputs[0])
    tree.links.new(half.outputs["Vector"], glow.inputs["Color"])
    tree.links.new(glow.outputs["Emission"], out_node.inputs["Surface"])
    up = float_image("up", BAKE)
    try:
        run_own("EMIT", up)
    finally:
        for n in (geo, half, glow):
            tree.nodes.remove(n)
        for s in was:
            tree.links.new(s, out_node.inputs["Surface"])
    scene.cycles.samples = SAMPLES
    H, P, N = rgba(hit)[..., :3], rgba(own)[..., :3], rgba(up)[..., :3] * 2 - 1
    if PARAMS.get("heightDebug"):
        np.savez_compressed(os.path.join(OUT, "height_debug.npz"), H=H, P=P, N=N, cov=covered(BAKE), extent=extent)
    h = ((H - P) * N).sum(-1)
    # A ray starts REACH out and stops REACH in (LONG_REACH times that, taken again): a height past that is no hit of
    # this texel's ray but two bakes that took the texel from different faces, at the islands' edges (0.6% of the Rodin
    # computer's texels, 1 texel from the edge at the median, up to 2.3 m off). Those, and misses, take their
    # neighbours' height, as the bake's margin fills texels past the islands' edges.
    ok = (np.abs(H).sum(-1) > 0) & (np.abs(h) <= LONG_REACH * REACH * extent)
    h[~ok] = 0.0
    for _ in range(MARGIN):
        if ok.all():
            break
        total = np.zeros_like(h)
        count = np.zeros_like(h)
        for axis, step in ((0, 1), (0, -1), (1, 1), (1, -1)):
            total += np.roll(np.where(ok, h, 0.0), step, axis)
            count += np.roll(ok, step, axis)
        grow = ~ok & (count > 0)
        h[grow] = total[grow] / count[grow]
        ok |= grow
    met = ok
    inside = covered(BAKE) & ok
    lo, hi = (float(h[inside].min()), float(h[inside].max())) if inside.any() else (0.0, 0.0)
    for img in (hit, own, up):
        bpy.data.images.remove(img)
    # texture density: UV units per world unit, one for the whole model (average_islands_scale made it even)
    uv_area = world_area = 0.0
    for o in low:
        m = o.data
        co = np.empty(len(m.vertices) * 3)
        m.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3) @ np.array(o.matrix_world)[:3, :3].T
        lv = np.empty(len(m.loops), dtype=np.int64)
        m.loops.foreach_get("vertex_index", lv)
        uv = np.empty(len(m.loops) * 2)
        m.uv_layers.active.data.foreach_get("uv", uv)
        tri, tuv = co[lv].reshape(-1, 3, 3), uv.reshape(-1, 3, 2)
        world_area += float(np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]), axis=1).sum()) / 2
        e1, e2 = tuv[:, 1] - tuv[:, 0], tuv[:, 2] - tuv[:, 0]
        uv_area += float(np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]).sum()) / 2
    # White is the light surface itself, black the deepest point under it. Parallax (Godot's, Unreal's bump offset into
    # the surface) sinks the texture from white down: with white at the highest point instead, every flat part read as
    # sunk 28 mm on the Rodin computer and slid sideways, each island its own way, tearing the seams. Where the heavy
    # surface stands out of the light one, parallax has nothing to show (it carves, it can't raise): white there.
    if lo < -1e-6 * extent:
        g = (1 - h / lo).clip(0, 1).astype(np.float32)
        img = float_image("height", BAKE)
        img.pixels.foreach_set(np.repeat(g[..., None], 4, -1).ravel())
        if BAKE != SIZE:
            img.scale(SIZE, SIZE)
        height = {"low": lo, "high": hi, "uvPerUnit": math.sqrt(uv_area / world_area) if world_area else 0.0,
                  "missedTexels": int((covered(BAKE) & ~met).sum()), "image": img}
    timings["height"] = round(time.time() - t, 1)


# Occlusion for an engine (the Godot package; glTF has a slot for occlusion but none for bent normals, and its occlusion
# darkens indirect light only): how much of the sky each point of the original sees, and from where on average, so the
# engine dims ambient light and reflections in its creases (specular occlusion: Activision, "Practical Real-Time
# Strategies for Accurate Indirect Occlusion", 2016; Godot does it from these two maps, a cone around the bent normal).
# Blender bakes no bent normal, so both come from Cycles lighting the original by a sky alone: white (cosine-weighted
# visibility, Blender's diffuse light without the colour: the AO), and coloured by direction, 0.5 + 0.5 * d. A point
# gathers sum(visible d * cos) over the sky; less half the white one, doubled, that is the bent normal unnormalised (the
# cosine distribution Godot's docs ask for). Direct light only (no bounces), the light model hidden from the rays (it
# lies on the original), every part of the original white and matt for these two passes (a metal reflects no diffuse
# light and would read black). The sky is unlimited (the model alone, how much of the sky a point sees), not the
# 10 % reach of the AO trial (2026-11-22). Same seed and samples, the same maps. Only with "occlusion".
OCCLUSION = bool(PARAMS.get("occlusion"))
occlusion = None
if OCCLUSION:
    t = time.time()
    OCC_SIZE = int(PARAMS.get("occlusionSize", max(256, SIZE // 2)))  # both are smooth over a hemisphere: half size
    OCC_SAMPLES = int(PARAMS.get("occlusionSamples", 64))

    def occ_image(name):
        img = bpy.data.images.new(name, OCC_SIZE, OCC_SIZE, alpha=True, float_buffer=True)
        img.colorspace_settings.name = "Non-Color"
        return img

    white = bpy.data.materials.new("occlusion_white")
    white.use_nodes = True
    bsdf = principled(white)
    bsdf.inputs["Base Color"].default_value = (1, 1, 1, 1)
    bsdf.inputs["Metallic"].default_value = 0.0
    bsdf.inputs["Roughness"].default_value = 1.0
    for o in high:
        if not o.material_slots:
            o.data.materials.append(None)
    was_slots = [(s, s.link, s.material) for o in high for s in o.material_slots]
    for s, _, _ in was_slots:
        s.link = "OBJECT"
        s.material = white
    was_seen = [(o, o.visible_diffuse, o.visible_glossy, o.visible_shadow, o.visible_transmission) for o in low]
    for o in low:
        o.visible_diffuse = o.visible_glossy = o.visible_shadow = o.visible_transmission = False
    was_world = scene.world
    sky = bpy.data.worlds.new("occlusion_sky")
    sky.use_nodes = True
    sky_nodes = sky.node_tree.nodes
    background = next(n for n in sky_nodes if n.type == "BACKGROUND")
    background.inputs["Strength"].default_value = 1.0
    scene.world = sky
    was_bounces = scene.cycles.max_bounces
    scene.cycles.max_bounces = 0
    scene.cycles.samples = OCC_SAMPLES
    lit_white, lit_dir, normal_high = occ_image("occlusion_white"), occ_image("occlusion_direction"), occ_image("occlusion_normal")
    try:
        background.inputs["Color"].default_value = (1, 1, 1, 1)
        run("DIFFUSE", lit_white, pass_filter={"DIRECT"})
        coords = sky_nodes.new("ShaderNodeTexCoord")  # in a world: the ray's direction (world space, Blender's Z up)
        half = sky_nodes.new("ShaderNodeVectorMath")
        half.operation = "MULTIPLY_ADD"
        half.inputs[1].default_value = (0.5, 0.5, 0.5)
        half.inputs[2].default_value = (0.5, 0.5, 0.5)
        sky.node_tree.links.new(coords.outputs["Generated"], half.inputs[0])
        sky.node_tree.links.new(half.outputs["Vector"], background.inputs["Color"])
        run("DIFFUSE", lit_dir, pass_filter={"DIRECT"})
        # the original's own normal: where no sky is seen, and to check the direction pass by (openSkyAgree)
        scene.cycles.samples = NORMAL_SAMPLES
        run("NORMAL", normal_high, normal_space="OBJECT")
    finally:
        scene.cycles.samples = SAMPLES
        scene.cycles.max_bounces = was_bounces
        scene.world = was_world
        bpy.data.worlds.remove(sky)
        for o, d, g, sh, tr in was_seen:
            o.visible_diffuse, o.visible_glossy, o.visible_shadow, o.visible_transmission = d, g, sh, tr
        for s, link, m in was_slots:
            s.material = m
            s.link = link
        bpy.data.materials.remove(white)
    W, D, NH = rgba(lit_white), rgba(lit_dir), rgba(normal_high)
    ao = W[..., 0].clip(0, 1)
    bent_world = 2 * D[..., :3] - W[..., :3]
    # Into the light model's object space (the normal bake's, which to_tangent takes): per texel, its triangle's part.
    where = occ_image("occlusion_where")
    run_self(where, 0)
    wh = rgba(where)
    triangle = np.rint(wh[..., 2]).astype(np.int64)
    owner = np.full(triangle.shape, -1)
    first = 1
    for k, o in enumerate(low):
        n = len(o.data.polygons)
        owner[(triangle >= first) & (triangle < first + n)] = k
        first += n
    bent = np.zeros_like(bent_world)
    for k, o in enumerate(low):
        at = owner == k
        bent[at] = bent_world[at] @ np.array(o.matrix_world)[:3, :3]  # M^T d: a normal goes back by the transpose
    length = np.linalg.norm(bent, axis=-1)
    met = (W[..., 3] > 0.5) & (length > 1e-6)
    # Where no sky is seen there is no direction: the original's own normal stands in, as bakers leave it.
    nh = NH[..., :3] * 2 - 1
    bent = np.where(met[..., None], bent / np.maximum(length, 1e-12)[..., None], nh)
    on = covered(OCC_SIZE)
    inside = on & met & (ao > 0.95)
    agree = float((bent[inside] * nh[inside]).sum(-1).mean()) if inside.any() else 1.0  # open sky: bent = normal
    object_space = np.concatenate([bent * 0.5 + 0.5, (W[..., 3:4] > 0.5).astype(np.float32)], -1).astype(np.float32)
    turned, edged = occ_image("occlusion_tangent"), occ_image("occlusion_edged")
    turned.pixels.foreach_set(to_tangent(object_space, wh).ravel())
    run_self(edged, MARGIN * OCC_SIZE // BAKE, show=turned)
    got = rgba(edged)
    got[(got[..., :3] == 0).all(-1)] = (0.5, 0.5, 1.0, 1.0)  # past the margin: straight up, as a flat normal map
    got[..., 3] = 1.0
    bent_img = image("bent", False, OCC_SIZE)
    bent_img.pixels.foreach_set(got.ravel())
    grey = W.copy()  # with the bake's own margin around the islands
    grey[..., :3] = grey[..., :1].clip(0, 1)
    grey[..., 3] = 1.0
    ao_img = image("occlusion", False, OCC_SIZE)
    ao_img.pixels.foreach_set(grey.ravel())
    occlusion = {"size": OCC_SIZE, "samples": OCC_SAMPLES, "meanAo": round(float(ao[on].mean()), 4) if on.any() else 1.0,
                 "openSkyAgree": round(agree, 4), "images": (ao_img, bent_img)}
    for img in (lit_white, lit_dir, normal_high, where, turned, edged):
        bpy.data.images.remove(img)
    timings["occlusion"] = round(time.time() - t, 1)

def png16(path, grey):
    """A 16-bit grey PNG of grey (0..1, rows from the bottom as Blender keeps them): written here, so no colour
    management touches the values."""
    import struct
    import zlib

    rows = np.flipud((grey.clip(0, 1) * 65535 + 0.5).astype(">u2"))
    raw = b"".join(b"\x00" + r.tobytes() for r in rows)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    head = struct.pack(">IIBBBBB", grey.shape[1], grey.shape[0], 16, 0, 0, 0, 0)
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


for img in maps.values():
    if img.size[0] != SIZE:
        img.scale(SIZE, SIZE)


# Out go the baked maps and, for every light mesh, each triangle corner as Blender holds it: position,
# normal (the smooth ones the normal map was baked against) and new UV. tools_node/graft.mjs puts them
# into the light model itself; exporting from Blender instead redid rigs: CesiumMan stood 57% off.
for name in ("normal",) if NORMAL_ONLY else ("baseColor", "metallicRoughness", "normal", *(("emissive",) if "emissive" in maps else ())):
    img = maps[name]
    img.filepath_raw = os.path.join(OUT, name + ".png")
    img.file_format = "PNG"
    img.save()
if height:
    png16(os.path.join(OUT, "height.png"), rgba(height.pop("image"))[..., 0])
if occlusion:
    for name, img in zip(("occlusion", "bent"), occlusion.pop("images")):
        img.filepath_raw = os.path.join(OUT, name + ".png")
        img.file_format = "PNG"
        img.save()
meshes = []
corners = []
for o in low:
    mesh = o.data
    if any(len(poly.vertices) != 3 for poly in mesh.polygons):
        raise SystemExit("the light model came in with faces that aren't triangles")
    n = len(mesh.loops)
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", co)
    loop_vertex = np.empty(n, dtype=np.int64)
    mesh.loops.foreach_get("vertex_index", loop_vertex)
    normals = np.empty(n * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get("vector", normals)
    uv = np.empty(n * 2, dtype=np.float32)
    mesh.uv_layers.active.data.foreach_get("uv", uv)
    corners.append(np.hstack([co.reshape(-1, 3)[loop_vertex], normals.reshape(-1, 3), uv.reshape(-1, 2)]).astype(np.float32))
    meshes.append({"name": mesh.name, "corners": n})
np.vstack(corners).tofile(os.path.join(OUT, "corners.f32"))
with open(os.path.join(OUT, "corners.json"), "w") as fh:
    json.dump(meshes, fh)
print(json.dumps({"bake": {"size": SIZE, "normalOnly": NORMAL_ONLY, "supersample": SUPER, "samples": SAMPLES, "reachPct": REACH * 100, "overlappedFaces": overlapped, "missedTexels": [missed_first, missed_left], "steepPct": round(100 * float(steep.mean()), 3) if steep.size else 0.0, "seconds": round(time.time() - t0, 1), "passes": timings, **({"height": height} if height else {}), **({"spread": spread} if spread else {}), **({"occlusion": occlusion} if occlusion else {}), **({"sizePick": size_pick} if size_pick else {})}}))
