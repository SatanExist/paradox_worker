// node web.mjs <in.glb> <out.glb> '{"textureSize":1024,"maxErrorPct":0.1,"compression":"auto"}'
// Makes a model light for a browser or a phone without changing how it looks: unpack, weld, join
// what draws with the same material, cut only the triangles the eye can't miss, textures smaller
// (colour maps to WebP), geometry compressed (meshopt or Draco, the smaller). The model stays where
// it was. Prints {steps, before, after} as JSON on stdout.
import { statSync, writeFileSync } from "node:fs";
import { ImageUtils, Logger, NodeIO } from "@gltf-transform/core";
import { ALL_EXTENSIONS } from "@gltf-transform/extensions";
import { cloneDocument, compactPrimitive, dedup, dequantize, draco, flatten, join, listTextureSlots, meshopt, prune, weld } from "@gltf-transform/functions";
import draco3d from "draco3dgltf";
import { MeshoptDecoder, MeshoptEncoder, MeshoptSimplifier } from "meshoptimizer";
import sharp from "sharp";

const [input, output, rawParams] = process.argv.slice(2);
if (!input || !output) {
  console.error("usage: node web.mjs <in.glb> <out.glb> [params-json]");
  process.exit(2);
}
const params = JSON.parse(rawParams || "{}");
const textureSize = Number(params.textureSize) || 1024;
// 0 turns the cut off; the default keeps the surface within 0.1% of the model's size.
const maxError = (params.maxErrorPct === undefined ? 0.1 : Number(params.maxErrorPct)) / 100;
const compression = ["meshopt", "draco"].includes(params.compression) ? params.compression : "auto";

const TRIANGLES = 4;
/**
 * The cut weighs normals, UVs and vertex colours next to the shape, as game.mjs does in its quality
 * mode: with the shape alone meshopt's error ran 2–4x under the measured deviation and the light
 * fell wrong; with these it lands close to what was asked. Colours count like UVs (both 0..1):
 * TRELLIS-style models carry their look in them.
 */
const WEIGHTS = { NORMAL: 0.5, TEXCOORD_0: 1.0, COLOR_0: 1.0 };
/**
 * Colour maps may lose a little, so lossy WebP (it halves colour resolution, 4:2:0, which the eye
 * forgives). Data maps — normals, metal/rough, AO — keep every channel apart: 4:4:4 JPEG, or
 * lossless WebP when the source had no losses to begin with (PNG). Lossless from a JPEG source
 * only keeps its artefacts at three times the size (the sword's normal map: 389 KB → 982 KB).
 */
const COLOR_SLOTS = new Set(["baseColorTexture", "emissiveTexture", "diffuseTexture", "specularGlossinessTexture"]);
const COLOR_QUALITY = 85;
const DATA_QUALITY = 90;
/** Only what sharp can read; KTX2 / Basis textures stay as they are. */
const READABLE = new Set(["image/jpeg", "image/png", "image/webp"]);
/** UV bits: 12 (the usual) is half a texel on a 2k map, and AI atlases are full of seams. */
const QUANTIZE = { quantizePosition: 14, quantizeNormal: 10, quantizeTexcoord: 14, quantizeColor: 8 };

/** What decides how fast it loads and draws: file, triangles, draw calls, textures. */
function stats(doc, path) {
  let triangles = 0;
  let vertices = 0;
  let drawCalls = 0;
  for (const scene of doc.getRoot().listScenes()) {
    scene.traverse((node) => {
      const mesh = node.getMesh();
      if (!mesh) return;
      for (const prim of mesh.listPrimitives()) {
        drawCalls++;
        if (prim.getMode() !== TRIANGLES) continue;
        const position = prim.getAttribute("POSITION");
        const indices = prim.getIndices();
        triangles += Math.floor((indices ? indices.getCount() : position ? position.getCount() : 0) / 3);
        vertices += position ? position.getCount() : 0;
      }
    });
  }
  let textureMax = 0;
  let textureBytes = 0;
  const formats = new Set();
  const textures = doc.getRoot().listTextures();
  for (const texture of textures) {
    const image = texture.getImage();
    if (!image) continue;
    textureBytes += image.byteLength;
    formats.add(ImageUtils.mimeTypeToExtension(texture.getMimeType()));
    const size = ImageUtils.getSize(image, texture.getMimeType());
    if (size) textureMax = Math.max(textureMax, size[0], size[1]);
  }
  return {
    fileMb: path ? Math.round((statSync(path).size / 1048576) * 100) / 100 : undefined,
    triangles,
    vertices,
    drawCalls,
    materials: doc.getRoot().listMaterials().length,
    textures: textures.length,
    textureFormats: [...formats].sort(),
    textureMaxPx: textureMax,
    textureMb: Math.round((textureBytes / 1048576) * 100) / 100,
  };
}

/** Each indexed triangle primitive with its positions and the weighed attributes side by side. */
function triangleMeshes(doc) {
  const out = [];
  for (const mesh of doc.getRoot().listMeshes()) {
    for (const prim of mesh.listPrimitives()) {
      const position = prim.getAttribute("POSITION");
      const indices = prim.getIndices();
      if (prim.getMode() !== TRIANGLES || !position || !indices) continue;
      const count = position.getCount();
      const parts = Object.entries(WEIGHTS)
        .map(([name, weight]) => [prim.getAttribute(name), weight])
        .filter(([accessor]) => accessor)
        // Colour alpha is mostly 1 everywhere; RGB is what shows.
        .map(([accessor, weight]) => [accessor, weight, Math.min(accessor.getElementSize(), 3)]);
      const stride = parts.reduce((n, [, , size]) => n + size, 0);
      const attributes = new Float32Array(count * stride);
      const weights = [];
      let offset = 0;
      for (const [accessor, weight, size] of parts) {
        const element = [];
        for (let i = 0; i < count; i++) {
          accessor.getElement(i, element);
          for (let k = 0; k < size; k++) attributes[i * stride + offset + k] = element[k];
        }
        for (let k = 0; k < size; k++) weights.push(weight);
        offset += size;
      }
      const positions = Float32Array.from(position.getArray());
      out.push({
        prim,
        positions,
        attributes,
        stride,
        weights,
        indices: Uint32Array.from(indices.getArray()),
        scale: MeshoptSimplifier.getScale(positions, 3),
      });
    }
  }
  return out;
}

const triangleCount = (prims) => prims.reduce((n, p) => n + p.indices.length / 3, 0);

/**
 * Smooth normals for primitives that came without any (TRELLIS, Step1X). A viewer shades those
 * flat: invisible on 500k tiny faces, plain facets once they are cut (the TRELLIS chest: normals
 * off by 17° on average). Each vertex gets the area-weighted normal of the faces around its
 * position, so UV seams don't crease, and the cut then weighs them like any other normals.
 */
function addSmoothNormals(doc) {
  let added = 0;
  for (const mesh of doc.getRoot().listMeshes()) {
    for (const prim of mesh.listPrimitives()) {
      const position = prim.getAttribute("POSITION");
      const indices = prim.getIndices();
      if (prim.getMode() !== TRIANGLES || !position || !indices || prim.getAttribute("NORMAL")) continue;
      const pos = Float32Array.from(position.getArray());
      const idx = indices.getArray();
      const remap = MeshoptSimplifier.generatePositionRemap(pos, 3);
      const sum = new Float64Array(pos.length);
      for (let i = 0; i < idx.length; i += 3) {
        const [a, b, c] = [idx[i] * 3, idx[i + 1] * 3, idx[i + 2] * 3];
        const ux = pos[b] - pos[a], uy = pos[b + 1] - pos[a + 1], uz = pos[b + 2] - pos[a + 2];
        const vx = pos[c] - pos[a], vy = pos[c + 1] - pos[a + 1], vz = pos[c + 2] - pos[a + 2];
        // The cross product's length is twice the area: bigger faces count more.
        const n = [uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx];
        for (const v of [idx[i], idx[i + 1], idx[i + 2]]) {
          const r = remap[v] * 3;
          sum[r] += n[0];
          sum[r + 1] += n[1];
          sum[r + 2] += n[2];
        }
      }
      const out = new Float32Array(pos.length);
      for (let v = 0; v < remap.length; v++) {
        const r = remap[v] * 3;
        const len = Math.hypot(sum[r], sum[r + 1], sum[r + 2]) || 1;
        out[v * 3] = sum[r] / len;
        out[v * 3 + 1] = sum[r + 1] / len;
        out[v * 3 + 2] = sum[r + 2] / len;
      }
      const accessor = doc.createAccessor().setType("VEC3").setArray(out).setBuffer(position.getBuffer());
      prim.setAttribute("NORMAL", accessor);
      added++;
    }
  }
  return added;
}

/** The ways a texture may be written, by what it holds, what it came as and whether it has alpha. */
function encodings(color, mime, alpha) {
  if (color) {
    const webp = ["webp", { quality: COLOR_QUALITY }];
    return alpha ? [webp] : [webp, ["jpeg", { quality: COLOR_QUALITY, mozjpeg: true }]];
  }
  const lossless = ["webp", { lossless: true }];
  if (mime === "image/png") return [lossless, ["png", { compressionLevel: 9 }]];
  // Already lossy: 4:4:4 JPEG, unless there is alpha to keep.
  return alpha ? [lossless] : [["jpeg", { quality: DATA_QUALITY, chromaSubsampling: "4:4:4", mozjpeg: true }]];
}

/**
 * Each texture at most `size` px on its longer side, written the smallest way allowed for it; one
 * that needed no shrinking is kept as it was unless that came out smaller. Returns how many changed.
 */
async function shrinkTextures(doc, size) {
  let changed = 0;
  for (const texture of doc.getRoot().listTextures()) {
    const mime = texture.getMimeType();
    const image = texture.getImage();
    if (!image || !READABLE.has(mime)) continue;
    const [w, h] = ImageUtils.getSize(image, mime);
    const scale = Math.min(1, size / Math.max(w, h));
    const slots = listTextureSlots(texture);
    const alpha = (await sharp(image).metadata()).hasAlpha;
    const color = slots.length > 0 && slots.every((slot) => COLOR_SLOTS.has(slot));
    let best = null;
    for (const [format, options] of encodings(color, mime, alpha)) {
      let pipeline = sharp(image);
      if (scale < 1) pipeline = pipeline.resize(Math.round(w * scale), Math.round(h * scale), { fit: "fill", kernel: "lanczos3" });
      const bytes = await pipeline.toFormat(format, options).toBuffer();
      if (!best || bytes.length < best.bytes.length) best = { format, bytes };
    }
    if (!best || (scale === 1 && best.bytes.length >= image.byteLength)) continue;
    texture.setImage(new Uint8Array(best.bytes.buffer, best.bytes.byteOffset, best.bytes.length)).setMimeType(`image/${best.format}`);
    const uri = texture.getURI();
    if (uri) texture.setURI(uri.replace(/\.[^./]+$/, `.${ImageUtils.mimeTypeToExtension(`image/${best.format}`)}`));
    changed++;
  }
  return changed;
}

await MeshoptDecoder.ready;
await MeshoptEncoder.ready;
await MeshoptSimplifier.ready;
// stdout carries the report alone: gltf-transform's notes stay off it, warnings go to stderr.
const io = new NodeIO()
  .setLogger(new Logger(Logger.Verbosity.WARN))
  .registerExtensions(ALL_EXTENSIONS)
  .registerDependencies({
    "draco3d.decoder": await draco3d.createDecoderModule(),
    "draco3d.encoder": await draco3d.createEncoderModule(),
    "meshopt.decoder": MeshoptDecoder,
    "meshopt.encoder": MeshoptEncoder,
  });

const doc = await io.read(input);
const before = stats(doc, input);
const steps = [];

// Plain geometry to work on; it is compressed again at the end.
await doc.transform(dequantize());
const UNPACK = new Set(["KHR_draco_mesh_compression", "EXT_meshopt_compression", "KHR_mesh_quantization"]);
for (const ext of doc.getRoot().listExtensionsUsed()) {
  if (UNPACK.has(ext.extensionName)) ext.dispose();
}

// One draw call per material: parts sharing a material are joined. Welding only merges identical
// vertices, so UV seams stay split and textures stay put.
await doc.transform(dedup(), flatten(), join(), weld());
steps.push("welded, parts with the same material joined");
// Extras on meshes speak of vertices and faces by number (Step1X: 1.3 MB of face lists), and those
// numbers mean nothing once welded and cut.
let extras = 0;
for (const mesh of doc.getRoot().listMeshes()) {
  for (const item of [mesh, ...mesh.listPrimitives()]) {
    if (Object.keys(item.getExtras()).length) extras++;
    item.setExtras({});
  }
}
if (extras) steps.push("mesh extras dropped (they number vertices that no longer exist)");
if (addSmoothNormals(doc)) steps.push("smooth normals added (the model had none)");

if (maxError > 0) {
  const prims = triangleMeshes(doc);
  // meshopt measures error against each primitive's own size; we speak of the whole model.
  const modelScale = Math.max(...prims.map((p) => p.scale), 1e-9);
  const was = triangleCount(prims);
  for (const p of prims) {
    const limit = (maxError * modelScale) / p.scale;
    [p.indices] = p.stride
      ? MeshoptSimplifier.simplifyWithAttributes(p.indices, p.positions, 3, p.attributes, p.stride, p.weights, null, 0, limit)
      : MeshoptSimplifier.simplify(p.indices, p.positions, 3, 0, limit);
    p.prim.setIndices(p.prim.getIndices().setArray(p.indices));
    compactPrimitive(p.prim);
  }
  const now = triangleCount(prims);
  if (now < was) steps.push(`triangles cut ${was} → ${now}, surface within ${maxError * 100}% of the model's size`);
}
await doc.transform(prune());

const shrunk = await shrinkTextures(doc, textureSize);
if (shrunk) steps.push(`${shrunk} textures made lighter, at most ${textureSize}px`);

// Quantized and compressed. meshopt also reorders triangles for the GPU's vertex cache and shrinks
// further when the server gzips it; Draco is smaller as a plain file (the rodin knight, 256k
// triangles: 4.05 MB meshopt, against the 3.53 MB its 1M-triangle Draco original came in). With
// "auto" both are written and the smaller file is kept.
const ENCODE = {
  meshopt: (d) => d.transform(meshopt({ encoder: MeshoptEncoder, level: "medium", ...QUANTIZE })),
  draco: (d) => d.transform(draco({ method: "edgebreaker", ...QUANTIZE })),
};
let chosen = null;
for (const name of compression === "auto" ? ["meshopt", "draco"] : [compression]) {
  const candidate = cloneDocument(doc);
  await ENCODE[name](candidate);
  const bytes = await io.writeBinary(candidate);
  if (!chosen || bytes.byteLength < chosen.bytes.byteLength) chosen = { name, doc: candidate, bytes };
}
writeFileSync(output, chosen.bytes);
steps.push(`geometry compressed (${chosen.name === "draco" ? "Draco" : "meshopt"})`);
const after = { ...stats(chosen.doc, output), compression: chosen.name };
process.stdout.write(JSON.stringify({ steps, before, after }));
