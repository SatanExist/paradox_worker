// node pairs.mjs <in.glb> <out.glb> [sheets]
// A thin part cut flat is two triangles on the same three vertices, facing apart. Blender's glTF import drops the
// second as a duplicate face (mesh.validate), so it came out with the first one's normals and texture: black
// triangles, 0.01-3.5 % of the surface at 5k, up to 0.23 % at 20k (2026-12-02). Here the second gets vertices of its
// own, for Blender only: graft.mjs finds the baked triangles by where they are, so the model itself stays as it was.
// The original goes through this too: Blender dropped now one, now the other of its pairs, so the same bake came out with
// 97-208 texels turned over each run (armor at 5k: 5 runs, 5 files; 3 runs the same so). Nothing is written without pairs.
// "sheets", for the cut: a wall's front and back sheet can meet in shared vertices, not only in pairs. Such a vertex's smooth
// normal points into the wall, so the bake's rays left from the wrong side: a torn light patch on the chest at 20k (2026-12-03).
// Every sheet gets a vertex of its own there (the idea of CGAL's duplicate_non_manifold_vertices), pairs included.
import { NodeIO } from "@gltf-transform/core";
import { ALL_EXTENSIONS } from "@gltf-transform/extensions";

const [inPath, outPath, mode] = process.argv.slice(2);

/** The second triangle on the same three vertices gets three of its own. */
function twins(idx, count, extra) {
  let found = 0;
  const seen = new Set();
  for (let c = 0; c + 2 < idx.length; c += 3) {
    const key = [idx[c], idx[c + 1], idx[c + 2]].sort((a, b) => a - b).join();
    if (!seen.has(key)) {
      seen.add(key);
      continue;
    }
    found++;
    for (let k = 0; k < 3; k++) {
      extra.push(idx[c + k]);
      idx[c + k] = count + extra.length - 1;
    }
  }
  return found;
}

/** Corners are one sheet when their triangles share a plain edge: two triangles, running opposite ways. */
function sheets(idx, count, extra) {
  const old = Uint32Array.from(idx);
  const next = (c) => (c % 3 === 2 ? c - 2 : c + 1);
  const triangle = (c) => {
    const f = c - (c % 3);
    return [old[f], old[f + 1], old[f + 2]].sort((a, b) => a - b).join();
  };
  const edges = new Map(); // an edge -> the corners it starts from
  for (let c = 0; c < old.length; c++) {
    const [a, b] = [old[c], old[next(c)]];
    const key = Math.min(a, b) * 67108864 + Math.max(a, b);
    if (edges.has(key)) edges.get(key).push(c);
    else edges.set(key, [c]);
  }
  const up = Int32Array.from(old, (_, i) => i);
  const find = (i) => {
    while (up[i] !== i) i = up[i] = up[up[i]];
    return i;
  };
  for (const corners of edges.values()) {
    const [p, q] = corners;
    if (corners.length !== 2 || old[p] !== old[next(q)]) continue;
    if (triangle(p) === triangle(q)) continue; // two triangles on the same three vertices are two sheets, not one round a rim
    for (const [x, y] of [[p, next(q)], [next(p), q]]) {
      const i = find(x);
      const j = find(y);
      if (i !== j) up[Math.max(i, j)] = Math.min(i, j);
    }
  }
  const first = new Map(); // a vertex -> the sheet that keeps it
  const given = new Map(); // another sheet -> its new vertex
  for (let c = 0; c < old.length; c++) {
    const sheet = find(c);
    if (!first.has(old[c])) first.set(old[c], sheet);
    if (first.get(old[c]) === sheet) continue;
    if (!given.has(sheet)) {
      extra.push(old[c]);
      given.set(sheet, count + extra.length - 1);
    }
    idx[c] = given.get(sheet);
  }
  return extra.length;
}

const io = new NodeIO().registerExtensions(ALL_EXTENSIONS);
const doc = await io.read(inPath);
let pairs = 0;
for (const mesh of doc.getRoot().listMeshes()) {
  for (const prim of mesh.listPrimitives()) {
    const position = prim.getAttribute("POSITION");
    if (prim.getMode() !== 4 || !prim.getIndices() || !position) continue;
    const idx = Uint32Array.from(prim.getIndices().getArray());
    const extra = []; // the old vertex each new one copies
    pairs += (mode === "sheets" ? sheets : twins)(idx, position.getCount(), extra);
    if (!extra.length) continue;
    const grown = (accessor) => {
      const size = accessor.getElementSize();
      const old = accessor.getArray();
      const out = new old.constructor(old.length + extra.length * size);
      out.set(old);
      extra.forEach((v, i) => out.set(old.subarray(v * size, (v + 1) * size), old.length + i * size));
      return doc.createAccessor().setType(accessor.getType()).setArray(out).setNormalized(accessor.getNormalized()).setBuffer(accessor.getBuffer());
    };
    for (const semantic of prim.listSemantics()) prim.setAttribute(semantic, grown(prim.getAttribute(semantic)));
    for (const target of prim.listTargets()) {
      for (const semantic of target.listSemantics()) target.setAttribute(semantic, grown(target.getAttribute(semantic)));
    }
    prim.setIndices(doc.createAccessor().setType("SCALAR").setArray(idx).setBuffer(position.getBuffer()));
  }
}
if (pairs) await io.write(outPath, doc);
console.log(JSON.stringify({ pairs }));
