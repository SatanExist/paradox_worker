// node game.mjs <in.glb> <out.glb> '{"targetTris":20000,"textureSize":2048,"maxErrorPct":0.5}'
// Makes a model fit for a game engine without losing what trimesh would drop (materials, UVs,
// textures, separate meshes): unpack, weld, cut triangles (separate pieces go only below the cut's error), shrink
// textures, stand it on the floor. Prints {steps, before, after, ...} as JSON on stdout.
//
// Two ways to cut: to a triangle budget (targetTris), or — with maxErrorPct — to as few
// triangles as keep the surface within that share of the model's size, targetTris then
// being the most it may keep.
import { readFileSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { join } from "node:path";
import { Logger, NodeIO } from "@gltf-transform/core";
import { ALL_EXTENSIONS } from "@gltf-transform/extensions";
import { center, compactPrimitive, dedup, dequantize, getBounds, prune, reorder, textureCompress, weld } from "@gltf-transform/functions";
import draco3d from "draco3dgltf";
import { MeshoptDecoder, MeshoptEncoder, MeshoptSimplifier } from "meshoptimizer";
import sharp from "sharp";
import { copies, stats, TRIANGLES } from "./stats.mjs";

const [input, output, rawParams] = process.argv.slice(2);
if (!input || !output) {
  console.error("usage: node game.mjs <in.glb> <out.glb> [params-json]");
  process.exit(2);
}
const params = JSON.parse(rawParams || "{}");
const targetTris = Number(params.targetTris) || 20000;
const textureSize = Number(params.textureSize) || 2048;
const maxError = Number(params.maxErrorPct) > 0 ? Number(params.maxErrorPct) / 100 : null;
// regularize: "light" or "full" asks meshopt for more even triangles. Off by default: the cuts have 2-10%
// needles (quality < 0.1) where originals have ~0, and "full" brings that to ~0, but on the bench props it
// cost looks (mech 10k baked 6.55 -> 9.9% noticeable, its antenna lost again; drill 0.6 -> 1.3%) and
// "light" was mixed. Kept for rigged models, where even triangles bend better.
const EVEN = { light: ["RegularizeLight"], full: ["Regularize"] }[params.regularize] ?? [];
// Points (float32 x,y,z) where an earlier cut lost detail: vertices there are kept (tools_ops.py).
// Copied into a buffer of its own: a small file's Buffer is a slice of Node's shared pool, and reading
// its .buffer whole gave 16384 floats of whatever else was in the pool (no point ever matched).
const keep = params.keepFile ? new Float32Array(new Uint8Array(readFileSync(params.keepFile)).buffer) : null;
// Points (float32 x,y,z, model space) no one can see from outside (tools_ops.py): a triangle with all
// three corners on them is left out before the cut.
const hidden = params.dropFile ? new Float32Array(new Uint8Array(readFileSync(params.dropFile)).buffer) : null;

/**
 * Separate pieces go only when they are smaller than the error the cut already allows everywhere else
 * (meshoptimizer's Prune, as Godot's importer uses it): a speck the generator left floating goes at a light
 * budget, a jewel on a crown or a fragment of a lattice stays as long as the rest of the model is kept finer.
 */
const PRUNE = ["Prune"];
/**
 * In the quality mode normals and UVs count too: with the shape alone meshopt's error estimate
 * ran 2–4x under the measured deviation, with these it lands close to what was asked.
 */
const NORMAL_WEIGHT = 0.5;
const UV_WEIGHT = 1.0;
/** To a budget: enough normal weight to keep the shading, UVs left to the locked seams. */
const BUDGET_NORMAL_WEIGHT = 0.2;
/**
 * For a bake the cut also moves the vertices it keeps (meshopt simplifyWithUpdate: each collapse puts the
 * vertex where the surface it stands for is closest, as Simplygon and InstaLOD do). Kept at the original's
 * own points, a cut on a convex part runs on chords inside the surface: outlines shaved by a pixel all round,
 * thin barrels and antennas thinner (silhouette area -0.4 %, operative 1.5M at 5k). Moved, the Hunyuan operative
 * read 2.61 -> 1.29 % noticeable at 10k (1024 px), 1.32 -> 0.59 at 20k, the Meshy pistol 11.1 -> 2.4 at 5k,
 * the mech 14.9 -> 13.8, never worse; by eye "much closer", bare shape too (2026-11-30). Without a bake
 * the old UVs and textures must stay where they are, so the plain cut keeps the original's points.
 */
const PLACE = Boolean(params.forBake);
/** How much a rigged vertex's pull (skinPull) counts, in both modes: of 0.5, 1, 2 and 4, 1 bent best over the clips. */
const SKIN_WEIGHT = 1.0;


/**
 * How often the GPU shades a vertex again (ACMR: vertex cache misses per triangle), drawn through a cache
 * of the last 16 vertices, primitive by primitive. Near 0.5 is as good as a mesh gets, 3 is no reuse at all.
 */
function vertexCacheMisses(doc) {
  let misses = 0;
  let triangles = 0;
  for (const mesh of doc.getRoot().listMeshes()) {
    for (const prim of mesh.listPrimitives()) {
      const indices = prim.getIndices();
      if (prim.getMode() !== TRIANGLES || !indices) continue;
      const cache = new Int32Array(16).fill(-1);
      let head = 0;
      for (const v of indices.getArray()) {
        if (cache.includes(v)) continue;
        cache[head] = v;
        head = (head + 1) % 16;
        misses++;
      }
      triangles += indices.getCount() / 3;
    }
  }
  return triangles ? Math.round((misses / triangles) * 1000) / 1000 : 0;
}

/**
 * Where a mesh sits in the model: the world matrix of the node that shows it biggest (a mesh can be
 * shown by several nodes, or none). Column-major, as glTF keeps it.
 */
function placement(mesh) {
  let best = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
  let bestScale = -1;
  for (const node of mesh.listParents()) {
    if (node.propertyType !== "Node") continue;
    const m = node.getWorldMatrix();
    const scale = Math.max(Math.hypot(m[0], m[1], m[2]), Math.hypot(m[4], m[5], m[6]), Math.hypot(m[8], m[9], m[10]));
    if (scale > bestScale) [best, bestScale] = [m, scale];
  }
  return best;
}

/** Column-major affine 4x4 inverse's translation: where the matrix's origin maps back to. */
function originOfInverse(m) {
  const [a, b, c, d, e, f, g, h, i] = [m[0], m[4], m[8], m[1], m[5], m[9], m[2], m[6], m[10]];
  const det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g) || 1e-30;
  const inv = [(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det,
    (f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det,
    (d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det];
  const [tx, ty, tz] = [m[12], m[13], m[14]];
  return [-(inv[0] * tx + inv[1] * ty + inv[2] * tz), -(inv[3] * tx + inv[4] * ty + inv[5] * tz), -(inv[6] * tx + inv[7] * ty + inv[8] * tz)];
}

/**
 * Where the bones pull each vertex of a rigged primitive: its joints' bind positions averaged by its
 * weights, over the mesh's size. On one bone, one value; blended over a joint, in between. Weighed in
 * the cut it keeps vertices that bend differently from merging: cut by shape alone, CesiumMan at 2000
 * triangles stood within 0.3% of the original at rest but 2.3% off in its walk, the fox 1.0% -> 5.7%.
 * Null for a primitive without a skin.
 */
function skinPull(prim, mesh, positions) {
  const node = mesh.listParents().find((n) => n.propertyType === "Node" && n.getSkin());
  const skin = node?.getSkin();
  if (!skin) return null;
  const sets = [0, 1, 2].map((k) => [prim.getAttribute(`JOINTS_${k}`), prim.getAttribute(`WEIGHTS_${k}`)]).filter(([j, w]) => j && w);
  if (!sets.length) return null;
  // A joint's bind position in the mesh's own space: the inverse bind matrix maps the mesh to the joint.
  const ibm = skin.getInverseBindMatrices();
  const joints = skin.listJoints().map((joint, j) => {
    if (ibm) return originOfInverse(ibm.getElement(j, []));
    const w = joint.getWorldMatrix();
    return [w[12], w[13], w[14]];
  });
  const size = MeshoptSimplifier.getScale(positions, 3) || 1;
  const count = positions.length / 3;
  const pull = new Float32Array(count * 3);
  const js = [];
  const ws = [];
  for (let v = 0; v < count; v++) {
    let total = 0;
    const at = [0, 0, 0];
    for (const [jointsAccessor, weightsAccessor] of sets) {
      jointsAccessor.getElement(v, js);
      weightsAccessor.getElement(v, ws);
      for (let k = 0; k < js.length; k++) {
        if (!ws[k] || !joints[js[k]]) continue;
        for (let c = 0; c < 3; c++) at[c] += ws[k] * joints[js[k]][c];
        total += ws[k];
      }
    }
    for (let c = 0; c < 3; c++) pull[v * 3 + c] = total ? at[c] / total / size : 0;
  }
  return pull;
}

/**
 * Each indexed triangle primitive with flat copies of its positions and of normals + UVs (+ skin pull
 * for a rigged one) side by side.
 */
function triangleMeshes(doc) {
  const out = [];
  // How many times each mesh is drawn: a mesh placed at several nodes (chess pieces, wheels) is drawn at each, and
  // at each copy GPU instancing places.
  const draws = new Map();
  for (const scene of doc.getRoot().listScenes()) {
    scene.traverse((node) => {
      const mesh = node.getMesh();
      if (mesh) draws.set(mesh, (draws.get(mesh) ?? 0) + copies(node));
    });
  }
  for (const mesh of doc.getRoot().listMeshes()) {
    const matrix = placement(mesh);
    for (const prim of mesh.listPrimitives()) {
      const position = prim.getAttribute("POSITION");
      const indices = prim.getIndices();
      if (prim.getMode() !== TRIANGLES || !position || !indices) continue;
      const count = position.getCount();
      const positions = Float32Array.from(position.getArray());
      const read = (accessor) => {
        if (!accessor) return null;
        const size = accessor.getElementSize();
        const data = new Float32Array(count * size);
        const element = [];
        for (let i = 0; i < count; i++) {
          accessor.getElement(i, element);
          for (let k = 0; k < size; k++) data[i * size + k] = element[k];
        }
        return data;
      };
      const parts = [
        ["normal", read(prim.getAttribute("NORMAL")), 3, NORMAL_WEIGHT, BUDGET_NORMAL_WEIGHT],
        ["uv", read(prim.getAttribute("TEXCOORD_0")), 2, UV_WEIGHT, 0],
        ["skin", skinPull(prim, mesh, positions), 3, SKIN_WEIGHT, SKIN_WEIGHT],
      ].filter(([, data]) => data);
      const stride = parts.reduce((n, [, , size]) => n + size, 0);
      const attributes = new Float32Array(count * stride);
      const weights = [];
      const budgetWeights = [];
      const channels = {};
      let offset = 0;
      for (const [name, data, size, weight, budgetWeight] of parts) {
        channels[name] = offset;
        for (let i = 0; i < count; i++) for (let k = 0; k < size; k++) attributes[i * stride + offset + k] = data[i * size + k];
        for (let k = 0; k < size; k++) {
          weights.push(weight);
          budgetWeights.push(budgetWeight);
        }
        offset += size;
      }
      out.push({
        prim,
        positions,
        attributes,
        stride,
        weights,
        budgetWeights,
        channels,
        matrix,
        draws: draws.get(mesh) ?? 0,
        indices: Uint32Array.from(indices.getArray()),
        scale: MeshoptSimplifier.getScale(positions, 3),
      });
    }
  }
  return out;
}

/**
 * Vertices on a skin cut: at one place with another vertex the bones pull differently (the auto rig parts
 * the skin where the generator fused parts that move apart, a fist grown into a thigh). Joined there, one
 * side's weights win and a web stretches between the parts again (20k cut of the Step1X knight,
 * 2026-11-16). A UV seam splits a point too, but both copies carry the same weights. Null without a skin.
 */
function skinCuts(p) {
  if (p.channels.skin === undefined) return null;
  const remap = MeshoptSimplifier.generatePositionRemap(p.positions, 3);
  const count = p.positions.length / 3;
  const pull = (v, c) => p.attributes[v * p.stride + p.channels.skin + c];
  const split = new Uint8Array(count);
  for (let v = 0; v < count; v++) {
    const r = remap[v];
    if (r !== v && (pull(v, 0) !== pull(r, 0) || pull(v, 1) !== pull(r, 1) || pull(v, 2) !== pull(r, 2))) split[r] = 1;
  }
  const cut = new Uint8Array(count);
  let any = false;
  for (let v = 0; v < count; v++) if (split[remap[v]]) any = cut[v] = 1;
  return any ? cut : null;
}

/** Where vertices at one place join: by position, but a skin cut's sides only with their own side. */
function joinByPosition(p) {
  const remap = MeshoptSimplifier.generatePositionRemap(p.positions, 3);
  if (!p.skinCut) return remap;
  const first = new Map();
  const at = p.channels.skin;
  return remap.map((r, v) => {
    if (!p.skinCut[v]) return r;
    const key = `${r}:${p.attributes[v * p.stride + at]},${p.attributes[v * p.stride + at + 1]},${p.attributes[v * p.stride + at + 2]}`;
    if (!first.has(key)) first.set(key, v);
    return first.get(key);
  });
}

/** meshoptimizer's per-vertex flag: in Permissive mode a protected vertex is not collapsed across its seam. */
const PROTECT = 2;

/** Skin cuts stay apart when seams are loosened: their vertices are protected (keeping any lock). */
function protectSkinCuts(prims) {
  for (const p of prims) {
    if (!p.skinCut) continue;
    p.lock ??= new Uint8Array(p.positions.length / 3);
    for (let v = 0; v < p.lock.length; v++) if (p.skinCut[v]) p.lock[v] |= PROTECT;
  }
}

/** Separate pieces, joined by position (UV seams split vertices, not the surface): the piece of each vertex. */
function pieces(p) {
  const remap = MeshoptSimplifier.generatePositionRemap(p.positions, 3);
  const parent = Uint32Array.from(remap.keys());
  const find = (x) => {
    while (parent[x] !== x) x = parent[x] = parent[parent[x]];
    return x;
  };
  for (let i = 0; i < p.indices.length; i += 3) {
    const a = find(remap[p.indices[i]]);
    for (const v of [p.indices[i + 1], p.indices[i + 2]]) {
      const r = find(remap[v]);
      if (r !== a) parent[r] = a;
    }
  }
  return Uint32Array.from(remap, find);
}

/** Before the cut: the piece of every vertex and the triangles of every piece, to tell later which ones went. */
function piecesBefore(prims) {
  return prims.map((p) => {
    const piece = pieces(p);
    const triangles = new Map();
    for (let i = 0; i < p.indices.length; i += 3) triangles.set(piece[p.indices[i]], (triangles.get(piece[p.indices[i]]) ?? 0) + 1);
    return { piece, triangles };
  });
}

/** Pieces the cut removed whole (collapses never join pieces, so the labels from before still hold). */
function piecesGone(prims, before) {
  let gone = 0;
  let triangles = 0;
  prims.forEach((p, k) => {
    const left = new Set();
    for (const v of p.indices) left.add(before[k].piece[v]);
    for (const [root, n] of before[k].triangles) {
      if (left.has(root)) continue;
      gone++;
      triangles += n;
    }
  });
  return { pieces: gone, triangles };
}

/**
 * Collapse triangles to `ratio` of them. Mostly the shape is weighed, normals a little: with the
 * shape alone the light fell wrong (models looked chrome), with full weights the shape error
 * doubled. How far the surface really moved is measured afterwards (tools_ops.py).
 */
/** Mark the vertices sitting exactly on the points to keep (seams split one point into several). */
function keepPoints(prims) {
  const wanted = new Set();
  for (let i = 0; i + 2 < keep.length; i += 3) wanted.add(`${keep[i]},${keep[i + 1]},${keep[i + 2]}`);
  let kept = 0;
  for (const p of prims) {
    p.lock = new Uint8Array(p.positions.length / 3);
    for (let v = 0; v < p.lock.length; v++) {
      if (wanted.has(`${p.positions[v * 3]},${p.positions[v * 3 + 1]},${p.positions[v * 3 + 2]}`)) {
        p.lock[v] = 1;
        kept++;
      }
    }
  }
  return kept;
}

/**
 * A test for points given in model space (float32 x,y,z): whether a vertex at (x, y, z) in model space is one
 * of them, within a hair (Python worked model space out in its own order of float operations).
 */
function pointsAt(points) {
  let span = 0;
  for (let i = 0; i < points.length; i++) span = Math.max(span, Math.abs(points[i]));
  const hair = Math.max(span, 1e-9) * 1e-7;
  const cellSize = 4 * hair;
  const cellKey = (ix, iy, iz) => (ix * 73856093) ^ (iy * 19349663) ^ (iz * 83492791);
  const grid = new Map();
  for (let i = 0; i < points.length; i += 3) {
    const k = cellKey(Math.floor(points[i] / cellSize), Math.floor(points[i + 1] / cellSize), Math.floor(points[i + 2] / cellSize));
    const list = grid.get(k);
    if (list) list.push(i);
    else grid.set(k, [i]);
  }
  return (x, y, z) => {
    for (let ix = Math.floor((x - hair) / cellSize); ix <= Math.floor((x + hair) / cellSize); ix++)
      for (let iy = Math.floor((y - hair) / cellSize); iy <= Math.floor((y + hair) / cellSize); iy++)
        for (let iz = Math.floor((z - hair) / cellSize); iz <= Math.floor((z + hair) / cellSize); iz++)
          for (const i of grid.get(cellKey(ix, iy, iz)) ?? [])
            if (Math.abs(points[i] - x) <= hair && Math.abs(points[i + 1] - y) <= hair && Math.abs(points[i + 2] - z) <= hair) return true;
    return false;
  };
}

/** Which vertices of a primitive sit on the points, placed where the model puts them. */
function onPoints(p, isOn) {
  const m = p.matrix;
  const count = p.positions.length / 3;
  const on = new Uint8Array(count);
  for (let v = 0; v < count; v++) {
    const [x, y, z] = [p.positions[v * 3], p.positions[v * 3 + 1], p.positions[v * 3 + 2]];
    on[v] = isOn(m[0] * x + m[4] * y + m[8] * z + m[12], m[1] * x + m[5] * y + m[9] * z + m[13], m[2] * x + m[6] * y + m[10] * z + m[14]) ? 1 : 0;
  }
  return on;
}

/** Leave out triangles whose three corners are all hidden points. Returns how many went. */
function dropHidden(prims) {
  const isHidden = pointsAt(hidden);
  let dropped = 0;
  for (const p of prims) {
    const off = onPoints(p, isHidden);
    const stay = [];
    for (let i = 0; i < p.indices.length; i += 3) {
      if (off[p.indices[i]] && off[p.indices[i + 1]] && off[p.indices[i + 2]]) dropped++;
      else stay.push(p.indices[i], p.indices[i + 1], p.indices[i + 2]);
    }
    p.indices = Uint32Array.from(stay);
  }
  return dropped;
}

function cut(prims, ratio, flags = []) {
  if (prims.length > 1) return cutTogether(prims, { targetTris: Math.floor(triangleCount(prims) * ratio), flags });
  for (const p of prims) {
    const target = Math.floor((p.indices.length / 3) * ratio) * 3;
    // Plain simplify takes no locks: with points to keep and nothing else to weigh, one zero attribute.
    const [attributes, stride, weights] = p.stride ? [p.attributes, p.stride, p.budgetWeights] : [new Float32Array(p.positions.length / 3), 1, [0]];
    if (PLACE) {
      const [kept] = budgetSimplify(placeRun(p.indices, p.positions, attributes, stride, weights, p.lock ?? null, target), Number.MAX_VALUE, flags, target);
      [p.indices, p.positions, p.placed] = [Uint32Array.from(kept), kept.positions, true];
      continue;
    }
    const run = (limit, fl) => p.stride || p.lock
      ? MeshoptSimplifier.simplifyWithAttributes(p.indices, p.positions, 3, attributes, stride, weights, p.lock ?? null, target, limit, fl)
      : MeshoptSimplifier.simplify(p.indices, p.positions, 3, target, limit, fl);
    [p.indices] = budgetSimplify(run, Number.MAX_VALUE, flags, target);
  }
}

/**
 * `run(limit, flags)` for budgetSimplify that moves the kept vertices (PLACE). simplifyWithUpdate writes into the
 * arrays it gets, and budgetSimplify may try several times, so every try works on its own copies; the kept
 * indices carry the moved positions along (`.positions`).
 */
function placeRun(indices, positions, attributes, stride, weights, lock, target) {
  return (limit, fl) => {
    const [idx, pos] = [indices.slice(), positions.slice()];
    const [count, error] = MeshoptSimplifier.simplifyWithUpdate(idx, pos, 3, attributes.slice(), stride, weights, lock, target, limit, fl);
    const kept = idx.subarray(0, count);
    kept.positions = pos;
    return [kept, error];
  };
}

/** A point in world space back where its mesh holds it: the inverse of the column-major affine `m`. */
function toLocal(m, x, y, z) {
  const [a, b, c, d, e, f, g, h, i] = [m[0], m[4], m[8], m[1], m[5], m[9], m[2], m[6], m[10]];
  const [px, py, pz] = [x - m[12], y - m[13], z - m[14]];
  const det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g);
  return [
    ((e * i - f * h) * px - (b * i - c * h) * py + (b * f - c * e) * pz) / det,
    (-(d * i - f * g) * px + (a * i - c * g) * py - (a * f - c * d) * pz) / det,
    ((d * h - e * g) * px - (a * h - b * g) * py + (a * e - b * d) * pz) / det,
  ];
}

/**
 * A budget cut may drop separate pieces (Prune) only when they are smaller than the error the cut needs to reach
 * the budget anyway. With no error limit, Prune drops whatever the collapses cannot shrink: when locked seams stall
 * the cut, that is the whole model (truck at 8000, Meshy pistol at 8000: 0 triangles, 2026-11-23). So the collapses
 * run alone first. When they reach the budget, their error is the bound. When locked seams stall them, the error
 * they climb to says nothing about the model (Hunyuan mech at 3000: 1.16, more than the model's size); the bound is
 * then the error the collapses need with seams loosened, which is what the caller does next. Prune runs again
 * within that bound, so a stall stays a stall and the caller loosens the seams. When Prune stayed within the bound
 * anyway (the usual case), its result is kept as it was. `run(limit, flags)` returns meshopt's [indices, error];
 * `target` is the index count asked for.
 */
function budgetSimplify(run, error, flags, target) {
  if (error !== Number.MAX_VALUE || !flags.includes("Prune")) return run(error, flags);
  const pruned = run(error, flags);
  const alone = flags.filter((f) => f !== "Prune");
  let [kept, bound] = run(error, alone);
  if (kept.length > target && !alone.includes("Permissive")) [, bound] = run(error, ["Permissive", ...alone]);
  return pruned[1] <= bound ? pruned : run(bound, flags);
}

/**
 * Several parts are cut as one: a single simplification over all of them, placed where they sit in
 * the model, so each collapse anywhere is weighed against every other and the triangles stay where
 * they hold the most shape. Cut one by one to the same share, a small detailed part (a sword next to
 * a drill) lost as big a share as a big smooth one. Normals, then UVs, side by side for every part
 * (zeros where a part has none); vertices of different parts are never merged.
 */
function cutTogether(prims, { targetTris = 0, error = Number.MAX_VALUE, budget = true, flags = [] }) {
  const LAYOUT = { normal: 0, uv: 3, skin: 5 };
  const STRIDE = 8;
  const offsets = [];
  let vertices = 0;
  for (const p of prims) {
    offsets.push(vertices);
    vertices += p.positions.length / 3;
  }
  const positions = new Float32Array(vertices * 3);
  const attributes = new Float32Array(vertices * STRIDE);
  const lock = prims.some((p) => p.lock) ? new Uint8Array(vertices) : null;
  const indices = new Uint32Array(prims.reduce((n, p) => n + p.indices.length, 0));
  let at = 0;
  prims.forEach((p, k) => {
    const m = p.matrix;
    const base = offsets[k];
    for (let v = 0; v < p.positions.length / 3; v++) {
      const [x, y, z] = [p.positions[v * 3], p.positions[v * 3 + 1], p.positions[v * 3 + 2]];
      positions[(base + v) * 3] = m[0] * x + m[4] * y + m[8] * z + m[12];
      positions[(base + v) * 3 + 1] = m[1] * x + m[5] * y + m[9] * z + m[13];
      positions[(base + v) * 3 + 2] = m[2] * x + m[6] * y + m[10] * z + m[14];
      for (const [name, size] of [["normal", 3], ["uv", 2], ["skin", 3]]) {
        if (p.channels[name] === undefined) continue;
        for (let c = 0; c < size; c++) attributes[(base + v) * STRIDE + LAYOUT[name] + c] = p.attributes[v * p.stride + p.channels[name] + c];
      }
    }
    if (lock && p.lock) lock.set(p.lock, base);
    for (const i of p.indices) indices[at++] = i + base;
  });
  const skin = [SKIN_WEIGHT, SKIN_WEIGHT, SKIN_WEIGHT];
  const weights = budget
    ? [BUDGET_NORMAL_WEIGHT, BUDGET_NORMAL_WEIGHT, BUDGET_NORMAL_WEIGHT, 0, 0, ...skin]
    : [NORMAL_WEIGHT, NORMAL_WEIGHT, NORMAL_WEIGHT, UV_WEIGHT, UV_WEIGHT, ...skin];
  const place = PLACE && budget;
  const run = place
    ? placeRun(indices, positions, attributes, STRIDE, weights, lock, targetTris * 3)
    : (limit, fl) => MeshoptSimplifier.simplifyWithAttributes(indices, positions, 3, attributes, STRIDE, weights, lock, targetTris * 3, limit, fl);
  const [kept] = budgetSimplify(run, error, flags, targetTris * 3);
  if (place) {
    // the moved vertices back into each part, where its mesh holds them
    prims.forEach((p, k) => {
      const base = offsets[k];
      p.positions = p.positions.slice();
      for (let v = 0; v < p.positions.length / 3; v++) {
        const w = (base + v) * 3;
        p.positions.set(toLocal(p.matrix, kept.positions[w], kept.positions[w + 1], kept.positions[w + 2]), v * 3);
      }
      p.placed = true;
    });
  }
  // back to the parts: each triangle belongs to the part of its first vertex
  const owner = (v) => {
    let lo = 0;
    let hi = offsets.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (offsets[mid] <= v) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  };
  const lists = prims.map(() => []);
  for (let i = 0; i < kept.length; i += 3) {
    const k = owner(kept[i]);
    lists[k].push(kept[i] - offsets[k], kept[i + 1] - offsets[k], kept[i + 2] - offsets[k]);
  }
  prims.forEach((p, k) => (p.indices = Uint32Array.from(lists[k])));
}

/** As few triangles as keep the surface (normals and UVs counted) within `error` of the model's size. */
function cutWithin(prims, error, modelScale) {
  if (prims.length > 1) return cutTogether(prims, { error, budget: false, flags: PRUNE });
  for (const p of prims) {
    const limit = (error * modelScale) / p.scale;
    [p.indices] = p.stride
      ? MeshoptSimplifier.simplifyWithAttributes(p.indices, p.positions, 3, p.attributes, p.stride, p.weights, null, 0, limit, PRUNE)
      : MeshoptSimplifier.simplify(p.indices, p.positions, 3, 0, limit, PRUNE);
  }
}

const triangleCount = (prims) => prims.reduce((n, p) => n + p.indices.length / 3, 0);
// Triangles drawn, as an engine draws them and stats() reports them: a mesh at two nodes counts twice. The budget is
// in these. Counted once a mesh, a model of repeated parts came out over it by as many times as they repeat:
// ABeautifulGame 22,408 at 10,000, a model with its twin inside 9,856 at 5,000 (2026-12-04).
const drawnCount = (prims) => prims.reduce((n, p) => n + p.draws * p.indices.length / 3, 0);


await MeshoptDecoder.ready;
await MeshoptSimplifier.ready;
const io = new NodeIO()
  .registerExtensions(ALL_EXTENSIONS)
  .registerDependencies({
    "draco3d.decoder": await draco3d.createDecoderModule(),
    "meshopt.decoder": MeshoptDecoder,
  });

const doc = await io.read(input);
// stdout carries the JSON result: gltf-transform's own notes ("prune: Removed …") would corrupt it.
doc.setLogger(new Logger(Logger.Verbosity.ERROR));
const before = stats(doc, input);
const steps = [];

// Plain geometry out: engines and our FBX export read it without decoders.
await doc.transform(dequantize());
const UNPACK = new Set(["KHR_draco_mesh_compression", "EXT_meshopt_compression", "KHR_mesh_quantization"]);
for (const ext of doc.getRoot().listExtensionsUsed()) {
  if (UNPACK.has(ext.extensionName)) ext.dispose();
}

// Welding only merges identical vertices, so UV seams stay split and textures stay put.
await doc.transform(dedup(), weld());
steps.push("welded");

const prims = triangleMeshes(doc);
for (const p of prims) p.skinCut = skinCuts(p);
if (hidden) {
  const dropped = dropHidden(prims);
  if (dropped) steps.push(`left out ${dropped} triangles no one can see from outside (under plates, inside shells)`);
}
if (params.forBake) {
  // The textures will be baked afterwards onto new UVs, so the old seams need not hold: the
  // triangles go where the shape is, joined across seams, with nothing but positions weighed.
  for (const p of prims) {
    const remap = joinByPosition(p);
    p.indices = p.indices.map((i) => remap[i]);
    if (p.channels.skin === undefined) {
      p.stride = 0;
      p.channels = {};
      continue;
    }
    // A rigged part keeps only its skin pull: where the bones bend it still matters, the old UVs don't.
    const count = p.positions.length / 3;
    const pull = new Float32Array(count * 3);
    for (let v = 0; v < count; v++) for (let c = 0; c < 3; c++) pull[v * 3 + c] = p.attributes[v * p.stride + p.channels.skin + c];
    [p.attributes, p.stride, p.channels] = [pull, 3, { skin: 0 }];
    p.weights = p.budgetWeights = [SKIN_WEIGHT, SKIN_WEIGHT, SKIN_WEIGHT];
  }
  steps.push("UV seams ignored: textures are baked afterwards");
}
// meshopt measures error against each primitive's own size; we speak of the whole model.
const modelScale = Math.max(...prims.map((p) => p.scale), 1e-9);

const cleaned = triangleCount(prims);
const labels = params.geometry ? null : piecesBefore(prims);
if (maxError !== null) {
  cutWithin(prims, maxError, modelScale);
  steps.push(`triangles cut within ${maxError * 100}% of the model's size`);
}
if (keep) steps.push(`kept ${keepPoints(prims)} vertices where a first cut lost detail`);
let seamsLoosened = false;
protectSkinCuts(prims);
let geometry;
if (params.geometry) {
  if (process.env.PW_GAME_GEOMETRY !== "1" || !params.forBake || !Number.isInteger(params.targetTris)
      || targetTris < 500 || targetTris > 200000 || ![512, 1024, 2048, 4096].includes(params.textureSize)
      || prims.length !== 1 || prims[0].draws !== 1 || keep || maxError) {
    throw new Error("unexpected geometry job");
  }
  const { prim, positions, indices } = prims[0];
  const cwd = process.env.PW_GAME_WORK;
  const bridge = fileURLToPath(new URL("../studio_bridge/game_geometry.py", import.meta.url));
  writeFileSync(join(cwd, "positions.bin"), positions);
  writeFileSync(join(cwd, "indices.bin"), Uint32Array.from(indices));
  const alphaMode = prim.getMaterial()?.getAlphaMode() ?? "OPAQUE";
  const run = spawnSync(process.env.PW_GAME_PYTHON, [bridge, String(targetTris), alphaMode], { cwd, encoding: "utf8" });
  if (run.error) throw run.error;
  if (run.status !== 0) throw new Error(run.stderr.trim().slice(-300));
  geometry = JSON.parse(run.stdout);
  const bytes = Uint8Array.from(readFileSync(join(cwd, "mesh.bin"))).buffer;
  const [n, m] = new Uint32Array(bytes, 0, 2);
  if (!m || m > targetTris || !n || bytes.byteLength !== 8 + 12 * (n + m)) throw new Error("invalid mesh");
  const xyz = new Float32Array(bytes, 8, 3 * n);
  const faces = new Uint32Array(bytes, 8 + 12 * n, 3 * m);
  const { BufferGeometry, BufferAttribute } = await import("three");
  const mesh = new BufferGeometry();
  mesh.setAttribute("position", new BufferAttribute(xyz, 3));
  mesh.setIndex(new BufferAttribute(faces, 1));
  mesh.computeVertexNormals();
  const buffer = prim.getAttribute("POSITION").getBuffer();
  const accessor = (type, array) => doc.createAccessor().setBuffer(buffer).setType(type).setArray(array);
  // No correspondence to the old UV islands, tangents, materials or vertex IDs survives a wrap.
  for (const name of prim.listSemantics()) prim.setAttribute(name, null);
  prim.setMaterial(null);
  prim.setIndices(accessor("SCALAR", faces));
  prim.setAttribute("POSITION", accessor("VEC3", xyz));
  prim.setAttribute("NORMAL", accessor("VEC3", mesh.getAttribute("normal").array));
  steps.push("static bake geometry " + geometry.route + " (" + m + " triangles)");
} else if (drawnCount(prims) > targetTris) {
  // The budget is what was asked for, so the error limit is off. UV seams stay locked, which
  // keeps textures in place; AI models are so full of seams that this can stop well short.
  // Joined across seams (forBake), only Permissive gets far: without it meshopt stalled at 8x the budget.
  // The cut counts each mesh's triangles once: where parts repeat unequally (16 pawns, 2 kings, 1 board) one cut by
  // the share lands over the budget (ABeautifulGame 12,734 at 10,000), so it is cut again by what is left, while that
  // still takes triangles off. Without repeated parts one cut lands on the budget, and a model stays as it was.
  const rounds = prims.some((p) => p.draws > 1) ? 4 : 1;
  const toBudget = (flags) => {
    for (let round = 0; round < rounds && drawnCount(prims) > targetTris * (round ? 1.05 : 1); round++) {
      const was = drawnCount(prims);
      cut(prims, targetTris / was, flags);
      if (drawnCount(prims) > was * 0.99) break;
    }
  };
  toBudget([...(params.forBake ? ["Permissive"] : []), ...EVEN, ...PRUNE]);
  steps.push(`triangles cut to ${targetTris}`);
  if (drawnCount(prims) > targetTris * 1.05) {
    // Only then let it collapse across seams: the budget is met, textures near seams may shift.
    toBudget(["Permissive", ...EVEN, ...PRUNE]);
    steps.push("UV seams loosened to reach the budget");
    seamsLoosened = true;
  }
}
const specks = geometry ? { pieces: 0, triangles: 0 } : piecesGone(prims, labels);
if (specks.pieces) steps.push(`removed ${specks.pieces} separate pieces smaller than the cut's error elsewhere (${specks.triangles} triangles)`);
let emptied = 0;
for (const p of prims) {
  if (geometry) continue;
  if (!p.indices.length) {
    // cut away entirely: a primitive with no triangles is not valid glTF, readers refuse the file
    p.prim.dispose();
    emptied++;
    continue;
  }
  if (p.placed) p.prim.getAttribute("POSITION").setArray(p.positions);
  p.prim.setIndices(p.prim.getIndices().setArray(p.indices));
  compactPrimitive(p.prim);
}
if (emptied) steps.push(`${emptied} parts too small for the budget left out`);

if (before.textureMaxPx > textureSize) {
  await doc.transform(textureCompress({ encoder: sharp, resize: [textureSize, textureSize] }));
  // Said plainly: the user asked for it to save memory, but up close it shows (the spellbook's 4096 px
  // engraving at 1024 looked smeared to the eye, 2026-10-28).
  steps.push(`textures shrunk from ${before.textureMaxPx}px to ${textureSize}px: up close they look softer than the original's`);
}

// Only PNG and JPEG are core glTF. WebP / AVIF need an extension (EXT_texture_webp / _avif, marked required) that
// game engine importers may not read: Unity's official glTFast lists no EXT_texture_webp (features page, 6.10,
// checked 2026-11-26), while AI generators ship WebP. So game files carry core formats only, chosen as graft.mjs
// does for baked maps: JPEG 90 (4:4:4) for colour-like maps, PNG for normal maps and for colour with alpha.
const root = doc.getRoot();
let converted = 0;
for (const t of root.listTextures()) {
  if (!/image\/(webp|avif)/.test(t.getMimeType())) continue;
  const mats = root.listMaterials();
  const lossless = mats.some((m) => m.getNormalTexture() === t) ||
    mats.some((m) => m.getBaseColorTexture() === t && m.getAlphaMode() !== "OPAQUE");
  const img = sharp(Buffer.from(t.getImage()));
  const out = await (lossless ? img.png({ compressionLevel: 9, adaptiveFiltering: true })
    : img.removeAlpha().jpeg({ quality: 90, chromaSubsampling: "4:4:4", mozjpeg: true })).toBuffer();
  t.setImage(new Uint8Array(out)).setMimeType(lossless ? "image/png" : "image/jpeg");
  if (t.getURI()) t.setURI(t.getURI().replace(/\.(webp|avif)$/i, lossless ? ".png" : ".jpg"));
  converted++;
}
if (converted) {
  for (const e of root.listExtensionsUsed()) if (/^EXT_texture_(webp|avif)$/.test(e.extensionName)) e.dispose();
  steps.push(`${converted} WebP/AVIF textures saved as JPEG/PNG: game engines' importers may not read WebP`);
}

/**
 * Where "on the floor" is measured from when GPU instancing places copies: the middle of all copies on X/Z, the lowest
 * point of any at Y. gltf-transform's bounds read the mesh at its node only, which glTF does not draw when the node
 * places copies (EXT_mesh_gpu_instancing): SimpleInstancing's 125 cubes spread over 0..10 were centred on one cube,
 * the whole grid moved 5 off the middle (2026-12-04). Null without instancing: the library's own bounds then.
 */
function drawnPivot(scene) {
  let instanced = false;
  scene.traverse((node) => { if (node.getMesh() && copies(node) > 1) instanced = true; });
  if (!instanced) return null;
  const lo = [Infinity, Infinity, Infinity];
  const hi = [-Infinity, -Infinity, -Infinity];
  const take = (m, positions) => {
    for (let i = 0; i < positions.length; i += 3) {
      const [x, y, z] = [positions[i], positions[i + 1], positions[i + 2]];
      for (let k = 0; k < 3; k++) {
        const v = m[k] * x + m[4 + k] * y + m[8 + k] * z + m[12 + k];
        lo[k] = Math.min(lo[k], v);
        hi[k] = Math.max(hi[k], v);
      }
    }
  };
  const times = (a, b) => { // column-major 4x4
    const out = new Array(16).fill(0);
    for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) out[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k];
    return out;
  };
  const compose = (t, q, sc) => { // translation, rotation (x, y, z, w), scale -> column-major
    const [x, y, z, w] = q;
    const r = [1 - 2 * (y * y + z * z), 2 * (x * y + z * w), 2 * (x * z - y * w),
      2 * (x * y - z * w), 1 - 2 * (x * x + z * z), 2 * (y * z + x * w),
      2 * (x * z + y * w), 2 * (y * z - x * w), 1 - 2 * (x * x + y * y)];
    return [r[0] * sc[0], r[1] * sc[0], r[2] * sc[0], 0, r[3] * sc[1], r[4] * sc[1], r[5] * sc[1], 0,
      r[6] * sc[2], r[7] * sc[2], r[8] * sc[2], 0, t[0], t[1], t[2], 1];
  };
  scene.traverse((node) => {
    const mesh = node.getMesh();
    if (!mesh) return;
    const world = node.getWorldMatrix();
    const positions = mesh.listPrimitives().map((p) => p.getAttribute("POSITION")?.getArray()).filter(Boolean);
    const instanced = node.getExtension("EXT_mesh_gpu_instancing");
    const n = copies(node);
    const read = (name, fallback) => {
      const a = instanced?.getAttribute(name);
      return (i) => (a ? a.getElement(i, []) : fallback);
    };
    const [T, R, S] = [read("TRANSLATION", [0, 0, 0]), read("ROTATION", [0, 0, 0, 1]), read("SCALE", [1, 1, 1])];
    for (let i = 0; i < n; i++) {
      const m = instanced ? times(world, compose(T(i), R(i), S(i))) : world;
      for (const p of positions) take(m, p);
    }
  });
  return [(lo[0] + hi[0]) / 2, lo[1], (lo[2] + hi[2]) / 2];
}

// On the floor: centred on X/Z, lowest point at Y=0 (glTF is Y up, metres).
await doc.transform(prune());
const scene = doc.getRoot().getDefaultScene() ?? doc.getRoot().listScenes()[0];
const lowBefore = getBounds(scene).min;
await doc.transform(center({ pivot: drawnPivot(scene) ?? "below" }));
const lowAfter = getBounds(scene).min;
steps.push("placed on floor");
// TRELLIS, TripoSR, Step1X and Hi3DGen name their root node "world", trimesh's own name for the base
// frame: reading the file, trimesh drops that node's transform — the move to the floor done just above.
for (const node of doc.getRoot().listNodes()) {
  if (node.getName() === "world") node.setName("root");
}

// Drawing order: triangles that share vertices one after another, vertices in the order they are first
// used, so the GPU shades each vertex about once and reads memory in a row. The shape doesn't change.
const cacheBefore = vertexCacheMisses(doc);
await MeshoptEncoder.ready;
await doc.transform(reorder({ encoder: MeshoptEncoder, target: "performance" }));
const vertexCache = { before: cacheBefore, after: vertexCacheMisses(doc) };
steps.push(`triangles put in the order a GPU draws fastest (vertex cache misses per triangle ${vertexCache.before} -> ${vertexCache.after})`);

await io.write(output, doc);
const after = { ...stats(doc, output), vertexCache };
process.stdout.write(
  JSON.stringify({
    steps,
    before,
    after,
    ...(geometry ? { geometry } : {}),
    budgetReached: after.triangles <= targetTris * (geometry ? 1 : 1.05),
    // Textures may now be drawn across where their pieces lay apart (tools_ops checks for streaks).
    seamsLoosened,
    specks,
    trianglesAfterCleanup: cleaned,
    // How far the model was moved, so the caller can lay the original over it and measure.
    shift: lowAfter.map((v, i) => v - lowBefore[i]),
  }),
);
