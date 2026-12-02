// node pairs.mjs <in.glb> <out.glb>
// A thin part cut flat is two triangles on the same three vertices, facing apart. Blender's glTF import drops the
// second as a duplicate face (mesh.validate), so it came out with the first one's normals and texture: black
// triangles, 0.01-3.5 % of the surface at 5k, up to 0.23 % at 20k (2026-12-02). Here the second gets vertices of its
// own, for Blender only: graft.mjs finds the baked triangles by where they are, so the model itself stays as it was.
// The original goes through this too: Blender dropped now one, now the other of its pairs, so the same bake came out with
// 97-208 texels turned over each run (armor at 5k: 5 runs, 5 files; 3 runs the same so). Nothing is written without pairs.
import { NodeIO } from "@gltf-transform/core";
import { ALL_EXTENSIONS } from "@gltf-transform/extensions";

const [inPath, outPath] = process.argv.slice(2);
const io = new NodeIO().registerExtensions(ALL_EXTENSIONS);
const doc = await io.read(inPath);
let pairs = 0;
for (const mesh of doc.getRoot().listMeshes()) {
  for (const prim of mesh.listPrimitives()) {
    const position = prim.getAttribute("POSITION");
    if (prim.getMode() !== 4 || !prim.getIndices() || !position) continue;
    const idx = Uint32Array.from(prim.getIndices().getArray());
    const seen = new Set();
    const extra = []; // the old vertex each new one copies
    for (let c = 0; c + 2 < idx.length; c += 3) {
      const key = [idx[c], idx[c + 1], idx[c + 2]].sort((a, b) => a - b).join();
      if (!seen.has(key)) {
        seen.add(key);
        continue;
      }
      pairs++;
      for (let k = 0; k < 3; k++) {
        extra.push(idx[c + k]);
        idx[c + k] = position.getCount() + extra.length - 1;
      }
    }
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
