"""Bake a heavy model's look onto its light game version, in Blender (headless).

  blender -b --factory-startup -P tools_blender/bake.py -- <high.glb> <low.glb> <out dir> '{"size":2048}'

The light version gets new UVs of its own (its cut ignored the old seams) and textures baked from the
heavy one, ray by ray: base colour, roughness, metalness and a tangent normal map that carries the shape
the cut took away. Writes the maps (PNG) and the light model's triangle corners with their new UVs and
normals into <out dir>, for tools_node/graft.mjs to put into the light model. Same files and settings
give the same pixels: Cycles on the CPU with a fixed seed and sample count, and the normal map turned into
tangent space against tools_node/tangents.mjs (node on the PATH; "tangents" in the settings says where it is).
Prints a JSON line on stdout.

With "unwrapOnly" it stops before the rays: the heavy model isn't read, and the light one's corners with their new UVs go to
<out dir> for tools_node/bake.mjs, which bakes the kept models many times faster (2026-12-03). What bake.mjs doesn't do
(the height map, the budget search's quick bakes, the materials in tools_ops._blender_bakes) is baked here.
"""

import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector

argv = sys.argv[sys.argv.index("--") + 1:]
HIGH, LOW, OUT = argv[:3]
PARAMS = json.loads(argv[3]) if len(argv) > 3 else {}
SIZE = int(PARAMS.get("size", 2048))
# A model coloured by its materials alone, no textures: only the normal map is baked, the materials stay.
# Baked into one atlas, BrainStem's 59 flat colours came out 86% of the picture off.
NORMAL_ONLY = bool(PARAMS.get("normalOnly"))
UNWRAP_ONLY = bool(PARAMS.get("unwrapOnly"))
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


high = [] if UNWRAP_ONLY else imported(HIGH)


def spec_default_material(objects, path):
    """A part with no material is drawn with glTF's default one: metallic 1, roughness 1 (glTF 2.0, 3.9.6), as
    three.js and the look check draw it. Blender's importer gives such a part its own "DefaultMaterial", a
    Principled BSDF at metallic 0, roughness 0.5: TripoSR's knight (vertex colours only) came out baked as dull
    plastic beside an original drawn as rough metal, and the look check called every baked cut 93% different
    (2026-11-30). The file's own materials keep their names, so only the importer's stand-ins are set."""
    with open(path, "rb") as fh:
        head = fh.read(20)
        own = {m.get("name") for m in json.loads(fh.read(struct.unpack("<I", head[12:16])[0])).get("materials", [])}
    for o in objects:
        for material in o.data.materials:
            if material and material.name.startswith("DefaultMaterial") and material.name not in own and material.node_tree:
                for node in material.node_tree.nodes:
                    if node.type == "BSDF_PRINCIPLED":
                        node.inputs["Metallic"].default_value = 1.0
                        node.inputs["Roughness"].default_value = 1.0


if not UNWRAP_ONLY:
    spec_default_material(high, HIGH)
# game.mjs stood the light one on the floor: move the heavy one the same way (glTF's Y up is Blender's Z).
sx, sy, sz = PARAMS.get("shift", [0, 0, 0])
for o in bpy.data.objects:
    if o.parent is None:
        o.location += Vector((sx, -sz, sy))
bpy.context.view_layer.update()
low = imported(LOW)
# A part that repeats (one mesh placed at several nodes: chess pieces, wheels) is one mesh with one set of UVs, so its
# places share texels: it is unwrapped and baked once, at its first place, as bakers treat instances. The other places
# get a copy of their own and stay out of the bakes. Shared, the mesh could not be changed at all ("Modifiers cannot be
# applied to multi-user data"): ABeautifulGame and NegativeScaleTest went unbaked (2026-12-04).
unique = []
for o in low:
    if any(o.data == u.data for u in unique):
        o.data = o.data.copy()
        o.hide_render = True
    else:
        unique.append(o)
low = unique
if not low or not (high or UNWRAP_ONLY):
    raise SystemExit("no meshes to bake")

# Morphing models are baked as they stand at rest, shape keys off. Rigged ones come here without their skin (tools_ops._without_skin).
for o in high + low:
    o.show_only_shape_key = bool(o.data.shape_keys)
    o.active_shape_key_index = 0
bpy.context.view_layer.update()

# The heavy model as one object. Selected-to-active runs the render engine once for each selected heavy object (Blender
# 4.5 object_bake_api.cc: RE_bake_engine in a loop over the high-poly objects; where each ray lands is found once, for
# all of them), and each run syncs the whole scene: ABeautifulGame's 49 parts made every pass 49 Cycles runs, 25-40 s a
# pass whatever the texture size, 2-4 min a quick bake. Joined, as bakers take one high mesh per bake group (Marmoset),
# it is one run a pass (two with mirrored parts, below). Each part as it renders (shape keys at rest), in its place in the world.
if len(high) > 1:
    depsgraph = bpy.context.evaluated_depsgraph_get()
    pieces = []
    for o in high:
        piece = bpy.data.objects.new(o.name, bpy.data.meshes.new_from_object(o.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph))
        scene_collection = bpy.context.scene.collection
        scene_collection.objects.link(piece)
        piece.matrix_world = o.matrix_world.copy()
        pieces.append(piece)
    for o in high:
        mesh = o.data
        bpy.data.objects.remove(o)
        if not mesh.users:
            bpy.data.meshes.remove(mesh)
    # Mirrored parts (negative scale) join only each other: join moves a part's points into the kept one's space but
    # does not turn its faces, so a mirrored part joined to a plain one came out inside out, its normals patchy
    # (NegativeScaleTest); between two mirrored ones the move is not a mirror. Blender's own bake marks such a part
    # flipped (is_flip_object), which the joined mirrored object still is.
    high = []
    for group in ([p for p in pieces if p.matrix_world.determinant() >= 0], [p for p in pieces if p.matrix_world.determinant() < 0]):
        if not group:
            continue
        bpy.ops.object.select_all(action="DESELECT")
        for piece in group:
            piece.select_set(True)
        bpy.context.view_layer.objects.active = group[0]
        if len(group) > 1:
            bpy.ops.object.join()
        high.append(group[0])
    bpy.context.view_layer.update()

corners = [o.matrix_world @ Vector(c) for o in high for c in o.bound_box]
extent = max(max(c[i] for c in corners) - min(c[i] for c in corners) for i in range(3)) or 1.0 if corners else 1.0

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
static_geometry = UNWRAP_ONLY and PARAMS.get("staticGeometry")


def sharp_corners(objects):
    """Record both sides before edge_split changes vertex IDs. Triangle loops stay in order."""
    pairs = []
    offset = 0
    for obj in objects:
        mesh = bmesh.from_edit_mesh(obj.data)
        mesh.faces.index_update()
        borders = {}
        for edge in mesh.edges:
            if not (edge.select or edge.is_boundary):
                continue
            sides = []
            for face in edge.link_faces:
                corners = {v: offset + 3 * face.index + k for k, v in enumerate(face.verts)}
                sides.append([corners[v] for v in edge.verts])
            if edge.is_manifold:
                pairs.append(sides)
            elif edge.is_boundary:
                # The input may already contain separate copies of a geometric edge.
                a, b = (v.co[:] for v in edge.verts)
                key = (a, b) if a < b else (b, a)
                borders.setdefault(key, []).append(sides[0] if a < b else sides[0][::-1])
        pairs.extend(sides for sides in borders.values() if len(sides) == 2)
        offset += 3 * len(mesh.faces)
    return np.asarray(pairs, dtype=np.int32).reshape(-1, 2, 2)


sharp_pairs = None
SHARP = float(PARAMS.get("sharp", 60))
if SHARP:
    bpy.ops.mesh.select_mode(type="EDGE")
    bpy.ops.mesh.select_all(action="DESELECT")
    bpy.ops.mesh.edges_select_sharp(sharpness=math.radians(SHARP))
    if static_geometry:
        sharp_pairs = sharp_corners(low)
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


def uv_islands(vertices, before, packed):
    """Faces belong together only along an edge continuous before AND after packing.
    Reconstructing from the result alone could hide two islands packed edge to edge.
    """
    parent = list(range(len(packed) // 3))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    edges = {}
    corners = zip(vertices, before, packed)
    for i in range(len(parent)):
        a, b, c = next(corners), next(corners), next(corners)
        for u, v in ((a, b), (b, c), (c, a)):
            key = (u, v) if u[0] < v[0] else (v, u)
            other = edges.setdefault(key, i)
            if other != i:
                parent[root(i)] = root(other)
    return np.fromiter(map(root, range(len(parent))), dtype=np.int32)


def uv_candidates(tri, labels, limit):
    """Self-query a binary hierarchy of UV boxes. Morton order only affects pruning."""
    lo, hi = tri.min(axis=1), tri.max(axis=1)
    bits = np.arange(10, dtype=np.int32)
    spread = (((np.arange(1024)[:, None] >> bits) & 1) << (2 * bits)).sum(axis=1)
    x, y = np.clip((lo + hi) * (512 / BAKE), 0, 1023).astype(int).T
    order = np.argsort(spread[x] + 2 * spread[y])
    # At every level the last unpaired box has just one child.
    levels = [(lo[order], hi[order])]
    while len(levels[-1][0]) > 1:
        left, right = levels[-1]
        starts = np.arange(0, len(left), 2)
        levels.append((np.minimum.reduceat(left, starts), np.maximum.reduceat(right, starts)))

    def descend(i, j, level):
        left, right = levels[level]
        valid = (i <= j) & (j < len(left))
        i, j = i[valid], j[valid]
        keep = ((left[i] <= right[j] + limit) & (left[j] <= right[i] + limit)).all(axis=1)
        i, j = i[keep], j[keep]
        if level == 0:
            a, b = order[i], order[j]
            different = labels[a] != labels[b]
            yield a[different], b[different]
            return
        # Bound temporary storage even for many superimposed boxes.
        for start in range(0, len(i), 8192):
            a, b = 2 * i[start:start + 8192], 2 * j[start:start + 8192]
            yield from descend(np.concatenate((a, a, a + 1, a + 1)),
                               np.concatenate((b, b + 1, b, b + 1)), level - 1)

    yield from descend(np.array([0]), np.array([0]), len(levels) - 1)


def uv_gap(tri, labels, limit):
    """Return min(actual distance, limit) in texels, including containment and contact."""
    def cross(a, b):
        return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]

    def edge_tests(a, b):
        # For CCW triangles a separating edge has all three opposite corners outside.
        edge = (np.roll(a, -1, axis=1) - a)[:, :, None]
        delta = b[:, None] - a[:, :, None]
        side = cross(edge, delta)
        separated = (side < 0).all(axis=2).any(axis=1)
        length2 = (edge * edge).sum(axis=-1)
        t = ((edge * delta).sum(axis=-1) / np.maximum(length2, 1e-100)).clip(0, 1)
        offset = delta - edge * t[..., None]
        return separated, (offset * offset).sum(axis=-1).min()

    reverse = cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]) < 0
    tri[reverse] = tri[reverse, ::-1]
    gap2 = limit ** 2
    for i, j in uv_candidates(tri, labels, limit):
        if not len(i):
            continue
        a, b = tri[i], tri[j]
        ab, d = edge_tests(a, b)
        ba, e = edge_tests(b, a)
        if not (ab | ba).all():
            return 0.0
        gap2 = min(gap2, d, e)
    return math.sqrt(gap2)


def split_sharp_uv(layers, coordinates, pairs):
    """A dangling sharp edge can still be connected around the other end of its fan."""
    uv = np.asarray(coordinates)
    left, right = pairs.transpose(1, 0, 2)
    # average_islands_scale can leave copies of the same UV one float32
    # step apart. Packing and the final V flip can round them back together.
    joined = np.all(np.abs(uv[left] - uv[right]) <= np.finfo(np.float32).eps, axis=(1, 2))
    if not joined.any():
        return coordinates
    # Cut the smaller incident triangle out of the chart. Rotate whole triangles
    # by quarter turns around the origin so scale, orientation and float precision
    # survive. Adjacent cuts need distinct turns, even at a chain endpoint.
    tri = uv.reshape(-1, 3, 2)
    a, b = tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    area = np.abs(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0])
    cuts = {}
    for i, j in pairs[joined, :, 0] // 3:
        if i not in cuts and j not in cuts:
            cuts[min((i, j), key=lambda face: (area[face], face))] = None
    offset = 0
    for obj, loops, layer in layers:
        turns = {}
        # In insertion order one neighbour (the other side of the cut) is
        # still untouched, leaving at most two occupied turns per triangle.
        for face in cuts:
            start = 3 * face - offset
            if not 0 <= start < len(loops):
                continue
            tri = loops[start:start + 3]
            used = {turns[f] for loop in tri for f in loop.edge.link_faces if f in turns}
            turn = next(k for k in (1, 2, 3) if k not in used)
            turns[tri[0].face] = turn
            for loop in tri:
                u, v = loop[layer].uv
                loop[layer].uv = ((-v, u), (-u, -v), (v, -u))[turn - 1]
        offset += len(loops)
        bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
    return [loop[layer].uv[:] for _, loops, layer in layers for loop in loops]


def pack_static(padding, target):
    """Keep the original unwrap and retry only a failed atlas, never a scaled result."""
    start = time.perf_counter()
    layers = []
    vertices = []
    offset = 0
    for obj in low:
        mesh = bmesh.from_edit_mesh(obj.data)
        mesh.verts.index_update()
        layer = mesh.loops.layers.uv.active
        loops = [loop for face in mesh.faces for loop in face.loops]
        layers.append((obj, loops, layer))
        vertices.extend(offset + loop.vert.index for loop in loops)
        offset += len(mesh.verts)

    def coordinates():
        return [loop[layer].uv[:] for _, loops, layer in layers for loop in loops]

    def area(t):
        ab, ac = t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]
        return np.abs(ab[:, 0] * ac[:, 1] - ab[:, 1] * ac[:, 0]).sum()

    original = coordinates()
    if sharp_pairs is not None:
        original = split_sharp_uv(layers, original, sharp_pairs)
    initial_area = area(np.asarray(original).reshape(-1, 3, 2))
    if not initial_area > 0:
        raise RuntimeError("empty UV atlas")
    history = []
    # Allow for rounding V to float32 again when graft writes 1 - V.
    limit = target + BAKE * float(np.finfo(np.float32).eps)
    for attempt, method in enumerate(("ADD", "ADD", "ADD", "FRACTION")):
        if attempt:
            source = iter(original)
            for obj, loops, layer in layers:
                for loop in loops:
                    loop[layer].uv = next(source)
                bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
        if method == "FRACTION":
            padding = target
        packed_at = time.perf_counter()
        if 'FINISHED' not in bpy.ops.uv.pack_islands(
                rotate=True, rotate_method="CARDINAL", scale=True, margin_method=method,
                margin=float(padding / BAKE), shape_method="CONCAVE"):
            raise RuntimeError("UV packing cancelled")
        check_at = time.perf_counter()
        packed = coordinates()
        tri = np.asarray(packed).reshape(-1, 3, 2)
        if not np.isfinite(tri).all() or tri.min() < 0 or tri.max() > 1:
            raise RuntimeError("packed UVs outside the atlas")
        scale = math.sqrt(area(tri) / initial_area)
        if not scale > 0:
            raise RuntimeError("collapsed UV atlas")
        labels = uv_islands(vertices, original, packed)
        gap = uv_gap(tri * BAKE, labels, limit)
        end = time.perf_counter()
        history.append(dict(method=method, padding=float(padding), scale=scale,
                            gapCappedPx=gap, packSec=check_at - packed_at,
                            checkSec=(packed_at - start) + (end - check_at)))
        if gap >= limit:
            if sharp_pairs is not None:
                exported = np.asarray(packed, dtype=np.float32)
                exported[:, 1] = 1 - exported[:, 1]
                left, right = sharp_pairs.transpose(1, 0, 2)
                if np.any(np.all(exported[left] == exported[right], axis=(1, 2))):
                    raise RuntimeError("sharp edge without a UV seam")
            return history
        # Two margins separate a pair. Compensate for the measured common scale.
        padding += (limit - gap) / (2 * scale)
        start = end
    raise RuntimeError(f"unsafe UV atlas after FRACTION: {gap:.6f} px < {limit:.6f} px")


# Quarter turns only: turned any way, lettering ran across the texel grid.
if static_geometry:
    # First ADD margin in pre-pack texels, then required clearance in final texels.
    uv_packing = pack_static(*{512: (1, 1), 1024: (2, 1.5), 2048: (3, 2), 4096: (4, 2)}[BAKE])
else:
    bpy.ops.uv.pack_islands(rotate=True, rotate_method="CARDINAL", scale=True,
                            margin_method="FRACTION", margin=GAP / BAKE, shape_method="CONCAVE")
overlapped.append(overlapping())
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
# Static geometry only. Blender can return a zero weighted normal on a valid fan.
# Supply the same oriented normal to MikkTSpace, the baker and graft, before UV splitting.
repaired_normals = 0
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
    if static_geometry:
        vectors = normals.reshape(-1, 3)
        bad = ~np.any(vectors, axis=1)
        if bad.any():
            xyz = co.reshape(-1, 3).astype(np.float64)
            a, b, c = xyz[loop_vertex].reshape(-1, 3, 3).transpose(1, 0, 2)
            faces = np.cross(b - a, c - a)
            sums = np.zeros_like(xyz)
            np.add.at(sums, loop_vertex, faces.repeat(3, axis=0))
            replacement = sums[loop_vertex[bad]]
            cancelled = ~np.any(replacement, axis=1)
            replacement[cancelled] = faces[np.flatnonzero(bad)[cancelled] // 3]
            lengths = np.linalg.norm(replacement, axis=1)
            if not (lengths > 0).all():
                raise SystemExit("invalid triangle normal")
            vectors[bad] = replacement / lengths[:, None]
            repaired_normals += int(bad.sum())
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


def write_corners():
    """For every light mesh, each triangle corner as Blender holds it: position, normal (the smooth ones the normal map is
    baked against) and new UV. tools_node/graft.mjs puts them into the light model itself; exporting from Blender instead
    redid rigs: CesiumMan stood 57% off."""
    meshes, corners = [], []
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
        if static_geometry:
            start = sum(len(part) for part in corners)
            normals[:] = corner_normals[start:start+n].ravel()
        else:
            mesh.corner_normals.foreach_get("vector", normals)
        uv = np.empty(n * 2, dtype=np.float32)
        mesh.uv_layers.active.data.foreach_get("uv", uv)
        corners.append(np.hstack([co.reshape(-1, 3)[loop_vertex], normals.reshape(-1, 3), uv.reshape(-1, 2)]).astype(np.float32))
        meshes.append({"name": mesh.name, "corners": n})
    np.vstack(corners).tofile(os.path.join(OUT, "corners.f32"))
    with open(os.path.join(OUT, "corners.json"), "w") as fh:
        json.dump(meshes, fh)
    return corners


if UNWRAP_ONLY:
    rows, at = [], 0
    for o, corner in zip(low, write_corners()):
        n = len(corner)
        loop_vertex = np.empty(n, dtype=np.int64)
        o.data.loops.foreach_get("vertex_index", loop_vertex)
        smooth = np.empty(len(o.data.vertices) * 3, dtype=np.float32)
        o.data.vertex_normals.foreach_get("vector", smooth)  # Blender's bake sends its rays along these, across sharp edges too
        m = np.array(o.matrix_world)
        turned = np.linalg.inv(m[:3, :3]).T  # for normals
        unit = lambda v: v / np.linalg.norm(v, axis=1, keepdims=True).clip(1e-20)
        normals, tangent = corner_normals[at:at + n], corner_tangents[at:at + n]
        if not np.array_equal(m[:3, :3], np.eye(3)):
            normals = unit(normals @ turned.T)
            tangent = np.hstack([unit(tangent[:, :3] @ m[:3, :3].T), tangent[:, 3:] * np.sign(np.linalg.det(m[:3, :3]))])
        rows.append(np.hstack([corner[:, :3] @ m[:3, :3].T + m[:3, 3], unit(smooth.reshape(-1, 3)[loop_vertex] @ turned.T),
                               normals, tangent, corner[:, 6:8]]).astype(np.float32))
        at += n
    np.vstack(rows).tofile(os.path.join(OUT, "light.f32"))
    with open(os.path.join(OUT, "light.json"), "w") as fh:
        json.dump({"margin": MARGIN, "reach": REACH, "overlapped": overlapped}, fh)
    print(json.dumps({"unwrap": {"seconds": round(time.time() - t0, 1),
                                 **({"repairedNormals": repaired_normals, "uvPacking": uv_packing} if static_geometry else {})}}))
    sys.exit(0)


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

# One object to bake into. Blender bakes selected-to-active into the active object only, so a light model of several
# parts was baked part by part, and each bake loads the whole scene again: TextureTransformMultiTest, 29 parts, ran past
# 3000 bakes and 15 minutes. Bakers bake all the parts of one texture set together (Marmoset's bake groups, the parts
# joined in Blender, as Djh Bake Batcher does), and part by part Blender's margin around one part's islands can paint
# over the next part's texels (Blender issue #83971). The parts are joined into a copy that only the bakes see, in world
# space; the parts themselves stay as they are for write_corners and the light file. One part is its own target.
if len(low) > 1:
    pieces = []
    for o in low:
        piece = o.copy()
        piece.data = o.data.copy()
        piece.parent = None
        piece.animation_data_clear()
        scene.collection.objects.link(piece)
        if piece.data.shape_keys:  # the rest shape stays (the bake sees it: show_only_shape_key, index 0)
            piece.shape_key_clear()
        piece.data.transform(o.matrix_world)
        piece.matrix_world = Matrix.Identity(4)
        pieces.append(piece)
    bpy.ops.object.select_all(action="DESELECT")
    for piece in pieces:
        piece.select_set(True)
    bpy.context.view_layer.objects.active = pieces[0]
    bpy.ops.object.join()
    targets = [pieces[0]]
    for o in low:
        o.hide_render = True
    # The joined copy's object space is world space: the corners' normals and tangents too, for to_tangent.
    at = 0
    for o in low:
        n = len(o.data.loops)
        m = np.array(o.matrix_world)[:3, :3]
        if not np.array_equal(m, np.eye(3)):
            unit = lambda v: v / np.linalg.norm(v, axis=1, keepdims=True).clip(1e-20)
            corner_normals[at:at + n] = unit(corner_normals[at:at + n] @ np.linalg.inv(m))
            corner_tangents[at:at + n, :3] = unit(corner_tangents[at:at + n, :3] @ m.T)
            corner_tangents[at:at + n, 3] *= np.sign(np.linalg.det(m))
        at += n
else:
    targets = low


def high_materials():
    """Each of the heavy model's materials once. Parts share materials (a repeated mesh always does): shine_packed run
    twice on one material left it glowing after unshine (the second undo put back the first one's glow), and the
    repeated chess pieces came out baked white (ABeautifulGame, 2026-12-04)."""
    found = []
    for o in high:
        for material in o.data.materials:
            if material is not None and material not in found:
                found.append(material)
    return found


def principled(material):
    return next((n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if material and material.use_nodes else None


def run(kind, img, margin=None, **extra):
    slot.image = img
    margin = MARGIN * img.size[0] // BAKE if margin is None else margin
    bpy.ops.object.select_all(action="DESELECT")
    for o in high:
        o.select_set(True)
    for i, o in enumerate(targets):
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
        for i, o in enumerate(targets):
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
    # A piece of the texels at a time, on several threads: the same numbers, and they fit the processor's cache.
    texels = np.flatnonzero(use)
    flat_out, flat_triangle = out.reshape(-1, 4), triangle.ravel()
    flat_normal, flat_where = normal.reshape(-1, normal.shape[-1]), where.reshape(-1, where.shape[-1])

    def piece(at):
        flat_out[at, :3] = turned_normals(flat_normal[at], flat_where[at], flat_triangle[at])

    with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
        list(pool.map(piece, [texels[k:k + 65536] for k in range(0, len(texels), 65536)]))
    return out


def turned_normals(normal, where, triangle):
    """to_tangent's numbers for a list of texels."""
    first = 3 * (triangle - 1)
    w0, w1 = where[:, 0].astype(np.float64), where[:, 1].astype(np.float64)
    w = np.stack([w0, w1, 1.0 - w0 - w1], -1)[..., None]
    corners = first[:, None] + np.arange(3)
    nn = (w * corner_normals[corners]).sum(1)
    tt = (w * corner_tangents[corners][..., :3]).sum(1)
    sign = np.where((w[..., 0] * corner_tangents[corners][..., 3]).sum(1) < 0, -1.0, 1.0)
    bb = np.cross(nn, tt) * sign[:, None]
    g = normal[:, :3].astype(np.float64) * 2.0 - 1.0
    # tangent * x + bitangent * y + normal * z = g, solved by the adjugate: the inverse's rows are bitangent x normal,
    # normal x tangent and tangent x bitangent over the determinant (only its sign matters, normalised after).
    v = np.stack([(np.cross(bb, nn) * g).sum(-1), (np.cross(nn, tt) * g).sum(-1), (np.cross(tt, bb) * g).sum(-1)], -1)
    v *= np.sign((tt * np.cross(bb, nn)).sum(-1))[:, None]
    v /= np.linalg.norm(v, axis=-1, keepdims=True)
    return (v * 0.5 + 0.5 + 1e-5).astype(np.float32)


def bake_normal(img, need=None):
    """The tangent-space normal map into img; past the base size a quarter at a time, each part with room around it for
    the margin, cut off when put together. `need` (texels of img, rows from the bottom): only the parts holding one of
    them are baked, the rest left flat. Each part's texels come from its own bake alone, so the parts baked are the
    same as in a whole run: again_longer takes only the missed texels, and the truck's 10 lay in one quarter of four
    (that pass 21.9 s, 2026-11-27)."""
    whole = img.size[0]
    parts = 2 if whole > BAKE else 1
    part = whole // parts
    pad = MARGIN * whole // BAKE if parts > 1 else 0
    side = part + 2 * pad
    margin = pad if parts > 1 else MARGIN * whole // BAKE
    normal, where = float_image("normal_object", side), float_image("normal_where", side)
    turned, edged = float_image("normal_tangent", side), float_image("normal_edged", side)
    uvs = []
    for o in targets:
        uv = np.empty(len(o.data.loops) * 2, dtype=np.float64)
        o.data.uv_layers.active.data.foreach_get("uv", uv)
        uvs.append(uv)
    done = np.empty((whole, whole, 4), dtype=np.float32)
    done[...] = (0.5, 0.5, 1.0, 1.0)
    for y in range(parts):
        for x in range(parts):
            if need is not None and not need[y * part:(y + 1) * part, x * part:(x + 1) * part].any():
                continue
            if parts > 1:
                for o, uv in zip(targets, uvs):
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
        for o, uv in zip(targets, uvs):
            o.data.uv_layers.active.data.foreach_set("uv", uv)
            o.data.update()
    img.pixels.foreach_set(done.ravel())
    for i in (normal, where, turned, edged):
        bpy.data.images.remove(i)


def shine(socket_name):
    """Make the heavy model glow with one of its inputs (as it is, texture or value) and nothing else."""
    for material in high_materials():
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
    for material in high_materials():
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
    for material in high_materials():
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


_covered = {}


def covered(size):
    """Texels whose centre lies on the light model's new UVs (rows from the bottom, as Blender keeps pixels), one
    texel in from the islands' edges. Kept once made: the UVs don't change after the unwrap (bake_normal moves them
    for its parts and puts them back before anything asks), and each call took ~1.5 s on 10k triangles."""
    if size not in _covered:
        _covered[size] = _covered_now(size)
    return _covered[size].copy()


def _covered_now(size):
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
    for o in targets:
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
    for o in targets:
        o.data.polygons.foreach_set("material_index", np.zeros(len(o.data.polygons), dtype=np.int32))
        o.data.materials.pop(index=len(o.data.materials) - 1)
        o.data.update()


def again_longer(name, img, bake_it):
    """Bake img once more with longer rays and take that for the texels the first rays missed (bake_it(img, those
    texels): a bake may skip what holds none of them)."""
    if missed is None or not missed.any():
        return
    side = img.size[0]
    where = np.repeat(np.repeat(missed, side // missed.shape[0], axis=0), side // missed.shape[0], axis=1)
    longer = image(name + "_longer", img.colorspace_settings.name == "sRGB", side)
    set_reach(LONG_REACH * REACH)
    set_aside()
    try:
        bake_it(longer, where)
    finally:
        set_reach(REACH)
        back_from_aside()
    a, b = rgba(img), rgba(longer)
    a[where] = b[where]
    img.pixels.foreach_set(a.ravel())
    bpy.data.images.remove(longer)


# A cut to a few hundred triangles stands off the original by more than the longer rays reach: those texels stayed
# empty, black in colour and 0 in roughness, so the barrel at 500 triangles showed black holes and glossy "metal" patches
# (2026-12-02). "far" is how far the cut stands off the original at most, measured (share of the size): the holes are
# baked again with rays twice as long each time, up to that and no further, so a ray does not look past what the cut can
# have moved. Texels next to a met one (islands' edges) take its value, as a baker's dilation does. Barrel at 100:
# 24.40 -> 10.83 % noticeable, at 500 3.72 -> 3.38; nothing empty (chest, pump at 5k), the same bytes. The budget
# search's quick bakes go without, so its numbers stay (2026-12-03).
FAR = float(PARAMS.get("far") or 0)
rungs, whole_cover, met_first, met_long = [], None, None, None


def hits(reach, need=None):
    """Texels whose ray meets the heavy model within reach (no margin); need: only the faces over those are asked."""
    global missed
    img = float_image("hits", BAKE)
    set_reach(reach)
    scene.cycles.samples = NORMAL_SAMPLES
    keep, missed = missed, need
    if need is not None:
        set_aside()
    try:
        run("POSITION", img, margin=0)
    finally:
        if need is not None:
            back_from_aside()
        missed = keep
        set_reach(REACH)
        scene.cycles.samples = SAMPLES
    a = rgba(img)[..., 3] > 0.5
    bpy.data.images.remove(img)
    return a & (whole_cover if need is None else need)


def plan_far(taken):
    """Islands' own texels no ray met: near a met one (the edges) they take its value, as Blender's margin does; real
    holes are asked again with longer and longer rays."""
    global whole_cover, met_first, met_long
    img = float_image("cover", BAKE)
    run_self(img, 0)
    whole_cover = np.rint(rgba(img)[..., 2]) >= 1
    bpy.data.images.remove(img)
    met_first = hits(REACH)
    asked = taken & whole_cover & ~met_first
    met_long = hits(LONG_REACH * REACH, asked) if asked.any() else asked
    good = met_first | met_long
    need = whole_cover & ~good & ~grown(good, MARGIN) & covered(BAKE)
    if need.any():  # with the hole its rim, or the rim would be the neighbour's smear
        need = grown(need, MARGIN + 1) & whole_cover & ~good
    reach = 2 * LONG_REACH
    while need.any() and reach / 2 * REACH < FAR:
        now = need & hits(reach * REACH, need)
        if now.any():
            rungs.append((reach, now))
        need &= ~now
        reach *= 2


_source = {}


def spread(img, good, ring):
    """Empty texels inside take the nearest good one's value; the margin around islands too, where that nearest one
    was not met by the first rays (Blender filled the margin from those alone)."""
    side = img.size[0] // BAKE
    if side not in _source:
        up = lambda x: np.repeat(np.repeat(x, side, 0), side, 1)
        fine, want = up(good), up((whole_cover | ring) & ~good)
        h, w = fine.shape
        at = np.where(fine.ravel(), np.arange(fine.size, dtype=np.int32), np.int32(-1))
        todo = np.flatnonzero(want)
        while todo.size:  # a step out at a time; only the texels still empty are looked at
            y, x = np.divmod(todo, w)
            got = np.full(todo.size, -1)
            for near in ((y - 1) % h * w + x, (y + 1) % h * w + x, y * w + (x - 1) % w, y * w + (x + 1) % w):
                got = np.where(got < 0, at[near], got)
            met = got >= 0
            if not met.any():
                break
            at[todo[met]] = got[met]
            todo = todo[~met]
        t = np.flatnonzero(want.ravel() & (at >= 0))
        f = at[t]
        use = up(whole_cover).ravel()[t] | ~up(met_first).ravel()[f]
        _source[side] = t[use], f[use]
    to, frm = _source[side]
    a = rgba(img).reshape(-1, 4)
    a[to] = a[frm]
    img.pixels.foreach_set(a.ravel())


def grown(mask, n):
    """The mask with n texels more around it."""
    for _ in range(n):
        m = mask.copy()
        m[1:] |= mask[:-1]; m[:-1] |= mask[1:]; m[:, 1:] |= mask[:, :-1]; m[:, :-1] |= mask[:, 1:]
        mask = m
    return mask


def far(name, img, bake_it):
    """The planned holes in one map, then what is still empty from the nearest texel met."""
    global missed, LONG_REACH
    if whole_cover is None:
        return
    keep, keep_reach = missed, LONG_REACH
    for k, mask in rungs:
        missed, LONG_REACH = mask, k
        if name == "normal" and img.size[0] > BAKE:  # at the colour maps' size: one pass, not a quarter at a time
            small = image("normal_far", False)
            again_longer(name, small, bake_it)
            y, x = np.nonzero(mask)
            got, n = rgba(small)[y, x], img.size[0] // BAKE
            bpy.data.images.remove(small)
            a = rgba(img)
            for i in range(n):
                for j in range(n):
                    a[y * n + i, x * n + j] = got
            img.pixels.foreach_set(a.ravel())
            del a
            continue
        again_longer(name, img, bake_it)
    missed, LONG_REACH = keep, keep_reach
    filled = met_first | met_long
    for _, mask in rungs:
        filled = filled | mask
    spread(img, filled, grown(whole_cover, MARGIN) & ~whole_cover)


t = time.time()
maps["normal"] = image("normal", False, BAKE * NORMAL_SUPER)
scene.cycles.samples = NORMAL_SAMPLES
bake_normal(maps["normal"])
scene.cycles.samples = SAMPLES
timings["normal"] = round(time.time() - t, 1)
missed_first = missed_left = 0


# A ray can meet the back of a sheet: where the cut lies deeper than REACH under the original's outer sheet, the ray
# starts between the outer and the inner one and goes into the inner one from behind. Nothing seen from outside is
# there, and it drew round dark patches (the knight's back, the chest's spikes, 2026-12-02): the TILT cap below only
# bends what came back. Such a texel counts as missed, as bakers do it (Marmoset's Ignore Backfaces): it is baked again
# with the longer rays, and taken only where those meet a front. In the normal map the islands' edges and margins
# count too, or the patch may stay as a thin line along a seam; not in the colour maps, where longer rays met other
# parts there (the mech at 20k close up 1.55 -> 1.72 %, 1.58 so). A real fold, turned over for the longer rays as well, stays for TILT.
# Texels left flat (misses, below) come out of the same pass: a second one took the knight 19 s more.
behind = longer = None
behind_first = behind_left = 0
if PARAMS.get("backs"):
    t = time.time()
    side = maps["normal"].size[0] // BAKE
    first = rgba(maps["normal"]).copy()
    back = first[..., 2] < 0.5
    missed = back.reshape(BAKE, side, BAKE, side).any(axis=(1, 3))
    behind_first = int(missed.sum())
    if not NORMAL_ONLY:
        flat = (np.abs(first[..., :3] - (0.5, 0.5, 1.0)) < 0.6 / 255).all(-1)
        missed |= covered(BAKE) & flat.reshape(BAKE, side, BAKE, side).any(axis=(1, 3))
    if behind_first:
        scene.cycles.samples = NORMAL_SAMPLES
        again_longer("normal", maps["normal"], bake_normal)
        scene.cycles.samples = SAMPLES
        longer = rgba(maps["normal"]).copy()
        met = back & (longer[..., 2] > 0.5) & ~(np.abs(longer[..., :3] - (0.5, 0.5, 1.0)) < 0.6 / 255).all(-1)
        first[met] = longer[met]
        maps["normal"].pixels.foreach_set(first.ravel())
        behind = met.reshape(BAKE, side, BAKE, side).any(axis=(1, 3))
        behind &= covered(BAKE)
        behind_left = int((back & ~met).reshape(BAKE, side, BAKE, side).any(axis=(1, 3)).sum())
    missed = None
    timings["normalBehind"] = round(time.time() - t, 1)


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
    missed = empty = misses()
    missed_first = int(missed.sum())
    if behind is not None:
        missed = missed | behind  # the other maps read the back there too
    if missed_first and FAR:
        tf = time.time()
        plan_far(missed)
        timings["farPlan"] = round(time.time() - tf, 1)
    again_longer("metallicRoughness", maps["metallicRoughness"], lambda img, need: run("EMIT", img))
    far("metallicRoughness", maps["metallicRoughness"], lambda img, need: run("EMIT", img))
    unshine(undo)
    timings["metallicRoughness"] = round(time.time() - t, 1)
    t = time.time()
    scene.cycles.samples = NORMAL_SAMPLES
    if longer is None:
        again_longer("normal", maps["normal"], bake_normal)
    elif empty.any():
        where = np.repeat(np.repeat(empty, side, axis=0), side, axis=1)
        first = rgba(maps["normal"]).copy()
        first[where] = longer[where]
        maps["normal"].pixels.foreach_set(first.ravel())
    far("normal", maps["normal"], bake_normal)
    scene.cycles.samples = SAMPLES
    missed_left = int((empty & misses()).sum())
    timings["normalLonger"] = round(time.time() - t, 1)

# Its own glow before shine() below rewires the emission to bake the other maps.
if not NORMAL_ONLY and glows():
    t = time.time()
    maps["emissive"] = image("emissive", True)
    run("EMIT", maps["emissive"])
    again_longer("emissive", maps["emissive"], lambda img, need: run("EMIT", img))
    far("emissive", maps["emissive"], lambda img, need: run("EMIT", img))
    timings["emissive"] = round(time.time() - t, 1)

# Base colour is baked as light the heavy model gives off too: Cycles' diffuse colour pass is base colour x
# (1 - metalness), which turned metal parts black.
for name, socket_name, colour in [] if NORMAL_ONLY else [("baseColor", "Base Color", True)]:
    t = time.time()
    shine(socket_name)
    maps[name] = image(name, colour)
    run("EMIT", maps[name])
    again_longer(name, maps[name], lambda img, need: run("EMIT", img))
    far(name, maps[name], lambda img, need: run("EMIT", img))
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
            for i, o in enumerate(targets):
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


for name in ("normal",) if NORMAL_ONLY else ("baseColor", "metallicRoughness", "normal", *(("emissive",) if "emissive" in maps else ())):
    img = maps[name]
    img.filepath_raw = os.path.join(OUT, name + ".png")
    img.file_format = "PNG"
    img.save()
if height:
    png16(os.path.join(OUT, "height.png"), rgba(height.pop("image"))[..., 0])
write_corners()
print(json.dumps({"bake": {"size": SIZE, "normalOnly": NORMAL_ONLY, "supersample": SUPER, "samples": SAMPLES, "reachPct": REACH * 100, "overlappedFaces": overlapped, "missedTexels": [missed_first, missed_left], **({"farTexels": [[k, int(m.sum())] for k, m in rungs]} if rungs else {}), "behindTexels": [behind_first, behind_left], "steepPct": round(100 * float(steep.mean()), 3) if steep.size else 0.0, "seconds": round(time.time() - t0, 1), "passes": timings, **({"height": height} if height else {})}}))
