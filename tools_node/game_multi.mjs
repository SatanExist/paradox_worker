// Private IPC for the flagged static path. Work in mesh-local coordinates.
// A shared mesh is baked once and keeps every original node transform.
import { readFileSync, writeFileSync } from "node:fs";
import { stats } from "./stats.mjs";
import { Document, Logger, NodeIO } from "@gltf-transform/core";
import { ALL_EXTENSIONS } from "@gltf-transform/extensions";
import { copyToDocument, getBounds, prune, unpartition } from "@gltf-transform/functions";

const [mode, input, output] = process.argv.slice(2);
if (process.env.PW_GAME_GEOMETRY !== "1") throw new Error("geometry disabled");
const io = new NodeIO().registerExtensions(ALL_EXTENSIONS);
const doc = await io.read(input);
doc.setLogger(new Logger(Logger.Verbosity.ERROR));
const scene = doc.getRoot().listScenes()[0];
const meshes = doc.getRoot().listMeshes();
const prims = meshes.flatMap(m => m.listPrimitives());
const plan = JSON.parse(readFileSync("plan.json", "utf8"));

function copy(target, source, prim) {
  for (const ext of source.getRoot().listExtensionsUsed()) target.createExtension(ext.constructor);
  return copyToDocument(target, source, [prim]).get(prim);
}

function scalePositions(prim, scale) {
  const pos = prim.getAttribute("POSITION");
  const data = pos.getArray();
  for (let i = 0; i < data.length; i++) data[i] *= scale;
}

const shift = [0, 0, 0];
if (mode === "split") {
  for (const [i, part] of plan.entries()) {
    if (!part.reduce) continue;
    const one = new Document();
    const p = copy(one, doc, prims[i]);
    // Use a power of two: the inverse conversion preserves float32 coordinates.
    scalePositions(p, part.scale);
    const node = one.createNode().setMesh(one.createMesh().addPrimitive(p));
    one.getRoot().setDefaultScene(one.createScene().addChild(node));
    await io.write(i + ".glb", one);
  }
} else if (mode === "join") {
  for (const mesh of meshes) {
    const parts = mesh.listPrimitives();
    for (const p of parts) mesh.removePrimitive(p);
    for (const old of parts) {
      const i = prims.indexOf(old);
      if (!plan[i].reduce) {
        mesh.addPrimitive(old);
        continue;
      }
      const one = await io.read(i + "-low.glb");
      const baked = one.getRoot().listMeshes()[0].listPrimitives()[0];
      // The per-part floor adjustment is on the discarded temporary node.
      const p = copy(doc, one, baked);
      scalePositions(p, 1 / plan[i].scale);
      const mat = old.getMaterial();
      p.getMaterial().setName(mat.getName()).setDoubleSided(mat.getDoubleSided());
      mesh.addPrimitive(p);
      old.dispose();
    }
  }
  await doc.transform(prune({ keepSolidTextures: true, keepAttributes: true }), unpartition());
  const { min, max } = getBounds(scene);
  for (let k = 0; k < 3; k++) shift[k] = k === 1 ? -min[k] : -(min[k] + max[k]) / 2;
  for (const root of scene.listChildren()) root.setTranslation(root.getTranslation().map((t, i) => t + shift[i]));
  await io.write(output, doc);
} else {
  throw new Error("invalid multi operation");
}

// Check the serialized result, including instance transforms and float32 rounding.
const asset = mode === "join" ? await io.read(output) : doc;
const draws = [];
const all = asset.getRoot().listMeshes().flatMap(m => m.listPrimitives());
if (all.length !== plan.length) throw new Error("primitive count changed");
asset.getRoot().listScenes()[0].traverse(node => {
  for (const p of node.getMesh()?.listPrimitives() ?? []) {
    draws.push({ part: all.indexOf(p), matrix: node.getWorldMatrix() });
  }
});
for (const [i, p] of all.entries()) {
  const pos = p.getAttribute("POSITION");
  writeFileSync(i + ".xyz", pos.getArray());
  const indices = p.getIndices()?.getArray() ?? Array.from({ length: pos.getCount() }, (_, j) => j);
  writeFileSync(i + ".idx", Uint32Array.from(indices));
}
writeFileSync("scene.json", JSON.stringify({ draws, shift, stats: stats(asset, mode === "join" ? output : input) }));
