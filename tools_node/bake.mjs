#!/usr/bin/env node
// Bakes the heavy model's look onto its light game version, many times faster than Blender: every texel sends 2 x 2 rays,
// each ray finds one place on the heavy model, and every map is read from that one place. Blender casts its rays anew
// for each map and again for each repeat with longer ones.
//
//   node bake.mjs <high.glb> <dir> '{"size":2048,"shift":[0,0,0],"normalOnly":false,"backs":true,"far":0.01}'
//
// <dir> holds what tools_blender/bake.py wrote with "unwrapOnly" (light.f32, light.json: the light model's corners with
// new UVs); the maps (PNG) go there too, for graft.mjs. The rules are bake.py's, and the reasons for them stand there:
// rays start `reach` out along the light model's smooth normals and look as far in; three times as far where one met
// nothing or a sheet's back; then twice as far each time, up to `far`; a normal tilts 30 degrees at most.
// The same bytes whatever the number of threads: each texel is worked out alone.
// Against Blender's bake on chest 20k and 5k, dog, knight and armor 20k (2026-12-03): the bake 36-60 -> 9-22 s, the
// judge's four numbers within 0.02, no difference by eye in the worst close-ups. Prints a JSON line on stdout.
import { readFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { isMainThread, parentPort, Worker, workerData } from "node:worker_threads";
import * as THREE from "three";
import { MeshBVH } from "three-mesh-bvh";

const SUB = 2; // rays a texel, each way
const LIGHT = 15; // floats a light corner: place 3, ray 3, normal 3, tangent 4, UV 2 (bake.py, unwrapOnly)
const TILT = Math.cos(Math.PI / 6);
const BAND = 16; // rows a thread takes at a time
const [REPEAT, CLAMP] = [10497, 33071];
// Ambient occlusion (P.ao: how far its rays look, as a share of the heavy model's box diagonal), as Substance's "AO from
// mesh" bakes it by default: rays spread by cosine over the half-sphere around the heavy model's own normal, as far as
// a tenth of the diagonal, a hit counting less the farther it is (linear); 1 = open, 0 = shut in. Every texel turns
// the same fixed set of directions by its own fixed angle: no chance in it, the same bytes each time. Tried against
// rays from the heavy model's vertices, read at the hits like a colour (2026-12-09): the same look, but its time grows
// with the original (mech, 2 M faces: +73 s against +33), this one's with the texture only.
const AO_RAYS = 32; // a texel's, shared out over its SUB x SUB places

const shared = (Kind, n) => new Kind(new SharedArrayBuffer(n * Kind.BYTES_PER_ELEMENT));

function geometry({ pos, index }) {
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  g.setIndex(new THREE.BufferAttribute(index, 1));
  return g;
}

const linear = (v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
const byte = (v) => Math.round(255 * Math.min(1, Math.max(0, v)));
const gamma = (v) => byte(v <= 0.0031308 ? v * 12.92 : 1.055 * Math.min(1, v) ** (1 / 2.4) - 0.055);

// ---------------------------------------------------------------- a thread: bands of rows until none are left

function work({ job, next }) {
  const { pos, index, nor, uvs, owner, colours, tang, light, size, reach, backs, normalOnly, maps, mats, far, tri, inside, ao, aoFar, bone, joints, weights, parentOf } = job;
  const bvh = MeshBVH.deserialize(job.bvh, geometry(job), { setIndex: false });
  const ray = new THREE.Ray();
  const fine = size * SUB;
  const LUT = new Float32Array(4097).map((_, i) => linear(i / 4096));
  const lut = (v) => LUT[(v * 4096 + 0.5) | 0];
  const count = { missed: 0, missedLeft: 0, behind: 0, behindLeft: 0, steep: 0, rays: 0, aoRays: 0 };

  const tex = [0, 0, 0];
  const at = (i, n, wrap) => {
    if (wrap === CLAMP) return Math.min(n - 1, Math.max(0, i));
    if (wrap === REPEAT) return ((i % n) + n) % n;
    const m = ((i % (2 * n)) + 2 * n) % (2 * n); // mirrored
    return m < n ? m : 2 * n - 1 - m;
  };
  /** A texture between its four nearest pixels, v downwards as in glTF. */
  const read = (t, u, v) => {
    const x = u * t.w - 0.5;
    const y = v * t.h - 0.5;
    const x0 = Math.floor(x);
    const y0 = Math.floor(y);
    const fx = x - x0;
    const fy = y - y0;
    const [xa, xb, ya, yb] = [at(x0, t.w, t.wrapS), at(x0 + 1, t.w, t.wrapS), at(y0, t.h, t.wrapT), at(y0 + 1, t.h, t.wrapT)];
    const [a, b, c, d] = [(ya * t.w + xa) * 3, (ya * t.w + xb) * 3, (yb * t.w + xa) * 3, (yb * t.w + xb) * 3];
    const [p, q, r, s] = [((1 - fx) * (1 - fy)) / 255, (fx * (1 - fy)) / 255, ((1 - fx) * fy) / 255, (fx * fy) / 255];
    for (let k = 0; k < 3; k++) tex[k] = t.data[a + k] * p + t.data[b + k] * q + t.data[c + k] * r + t.data[d + k] * s;
  };

  // where the last ray met the heavy model: the triangle's first corner, its vertices, the place between them
  const H = { f: 0, i0: 0, i1: 0, i2: 0, w0: 0, w1: 0, w2: 0 };
  const e1 = [0, 0, 0];
  const e2 = [0, 0, 0];
  const edges = () => {
    for (let k = 0; k < 3; k++) {
      const o = pos[H.i0 * 3 + k];
      e1[k] = pos[H.i1 * 3 + k] - o;
      e2[k] = pos[H.i2 * 3 + k] - o;
    }
  };
  const cast = (px, py, pz, dx, dy, dz, out) => {
    count.rays++;
    ray.origin.set(px + dx * out, py + dy * out, pz + dz * out);
    ray.direction.set(-dx, -dy, -dz);
    const hit = bvh.raycastFirst(ray, THREE.DoubleSide, 0, 2 * out);
    if (!hit) return false;
    H.f = hit.faceIndex * 3;
    H.i0 = index[H.f];
    H.i1 = index[H.f + 1];
    H.i2 = index[H.f + 2];
    edges();
    const a = H.i0 * 3;
    const [wx, wy, wz] = [hit.point.x - pos[a], hit.point.y - pos[a + 1], hit.point.z - pos[a + 2]];
    const uu = e1[0] * e1[0] + e1[1] * e1[1] + e1[2] * e1[2];
    const uv = e1[0] * e2[0] + e1[1] * e2[1] + e1[2] * e2[2];
    const vv = e2[0] * e2[0] + e2[1] * e2[1] + e2[2] * e2[2];
    const wu = wx * e1[0] + wy * e1[1] + wz * e1[2];
    const wv = wx * e2[0] + wy * e2[1] + wz * e2[2];
    const D = uu * vv - uv * uv;
    const s = Math.min(1, Math.max(0, D ? (vv * wu - uv * wv) / D : 0));
    const t = Math.min(1 - s, Math.max(0, D ? (uu * wv - uv * wu) / D : 0));
    H.w0 = 1 - s - t;
    H.w1 = s;
    H.w2 = t;
    return true;
  };

  const n = [0, 0, 0];
  const unit = (v) => {
    const l = Math.hypot(v[0], v[1], v[2]) || 1;
    for (let k = 0; k < 3; k++) v[k] /= l;
  };
  const uvAt = (k) => uvs[H.i0 * 2 + k] * H.w0 + uvs[H.i1 * 2 + k] * H.w1 + uvs[H.i2 * 2 + k] * H.w2;
  const matAt = () => mats[owner ? owner[H.i0] : 0];
  /** The heavy model's own normal there, its normal map on it, into n. */
  const heavyNormal = () => {
    if (nor) for (let k = 0; k < 3; k++) n[k] = nor[H.i0 * 3 + k] * H.w0 + nor[H.i1 * 3 + k] * H.w1 + nor[H.i2 * 3 + k] * H.w2;
    if (!nor || !(n[0] || n[1] || n[2])) {
      edges();
      n[0] = e1[1] * e2[2] - e1[2] * e2[1];
      n[1] = e1[2] * e2[0] - e1[0] * e2[2];
      n[2] = e1[0] * e2[1] - e1[1] * e2[0];
    }
    unit(n);
    const m = matAt();
    if (!m.normal || !tang) return;
    read(m.normal, uvAt(0), uvAt(1));
    const x = (tex[0] * 2 - 1) * m.normalScale;
    const y = (tex[1] * 2 - 1) * m.normalScale;
    const z = tex[2] * 2 - 1;
    const c = H.f * 4; // tangents are a corner's, not a vertex's
    const t = [0, 1, 2].map((k) => tang[c + k] * H.w0 + tang[c + 4 + k] * H.w1 + tang[c + 8 + k] * H.w2);
    const sign = tang[c + 3] < 0 ? -1 : 1;
    const b = [(n[1] * t[2] - n[2] * t[1]) * sign, (n[2] * t[0] - n[0] * t[2]) * sign, (n[0] * t[1] - n[1] * t[0]) * sign];
    for (let k = 0; k < 3; k++) n[k] = t[k] * x + b[k] * y + n[k] * z;
    unit(n);
  };

  const T = [0, 0, 0];
  /** n in the light triangle's tangent space, as Blender's bake turns it (bake.cc, RE_bake_normal_world_to_tangent). */
  const turn = (f, a, b, c) => {
    const L = f * 3 * LIGHT;
    const mix = (k) => light[L + k] * a + light[L + LIGHT + k] * b + light[L + 2 * LIGHT + k] * c;
    const [nx, ny, nz, tx, ty, tz] = [mix(6), mix(7), mix(8), mix(9), mix(10), mix(11)];
    const sign = light[L + 12] < 0 ? -1 : 1;
    const [bx, by, bz] = [(ny * tz - nz * ty) * sign, (nz * tx - nx * tz) * sign, (nx * ty - ny * tx) * sign];
    const [cx, cy, cz] = [by * nz - bz * ny, bz * nx - bx * nz, bx * ny - by * nx];
    const s = tx * cx + ty * cy + tz * cz < 0 ? -1 : 1;
    T[0] = (cx * n[0] + cy * n[1] + cz * n[2]) * s;
    T[1] = ((ny * tz - nz * ty) * n[0] + (nz * tx - nx * tz) * n[1] + (nx * ty - ny * tx) * n[2]) * s;
    T[2] = ((ty * bz - tz * by) * n[0] + (tz * bx - tx * bz) * n[1] + (tx * by - ty * bx) * n[2]) * s;
    unit(T);
  };

  const sums = new Float64Array(12); // normal 3, -, base colour 3, roughness, metalness, glow 3
  const colourAt = () => {
    const m = matAt();
    const u = uvs ? uvAt(0) : 0;
    const v = uvs ? uvAt(1) : 0;
    if (m.base) read(m.base, u, v);
    for (let k = 0; k < 3; k++) {
      let c = m.factor[k] * (m.base ? lut(tex[k]) : 1);
      if (colours) c *= colours[H.i0 * 3 + k] * H.w0 + colours[H.i1 * 3 + k] * H.w1 + colours[H.i2 * 3 + k] * H.w2;
      sums[4 + k] += c;
    }
    if (m.mr) read(m.mr, u, v);
    sums[7] += m.rough * (m.mr ? tex[1] : 1);
    sums[8] += m.metal * (m.mr ? tex[2] : 1);
    if (!maps.emissive) return;
    if (m.glowMap) read(m.glowMap, u, v);
    for (let k = 0; k < 3; k++) sums[9 + k] += m.glow[k] * (m.glowMap ? lut(tex[k]) : 1);
  };

  // ---- ambient occlusion
  const hammer = Array.from({ length: AO_RAYS }, (_, j) => { // Hammersley's points, the second by bits turned over
    let r = 0;
    for (let b = 1, k = j; k; b++, k >>= 1) r += (k & 1) / 2 ** b;
    return [(j + 0.5) / AO_RAYS, r];
  });
  const hash = (i) => { // a fixed number in [0, 1) for each texel
    let h = (i ^ 0x9e3779b9) >>> 0;
    h = Math.imul(h ^ (h >>> 16), 0x85ebca6b) >>> 0;
    h = Math.imul(h ^ (h >>> 13), 0xc2b2ae35) >>> 0;
    return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
  };
  const g = [0, 0, 0];
  const aoRay = new THREE.Ray();
  // A moving model (bone): only parts that move together shade each other, the same bone or one next to it (its
  // parent or child), as an artist's bake groups would (Substance's matching by name, Marmoset's bake groups); a ray
  // goes on through other parts as if they were not there. A place moved by several bones takes each by its weight,
  // as skinning moves it: hard groups left steps along the bones' borders (CesiumMan's neck, 2026-12-09). A part no
  // bone moves shades only such parts.
  const boneOf = (a, b, c) => (bone[b] === bone[c] ? bone[b] : bone[a]);
  const together = (p, q) => p === q || (p >= 0 && q >= 0 && (parentOf[p] === q || parentOf[q] === p));
  const AO_TRIES = 8; // other parts a ray passes at most before it is taken as open
  const mineB = new Int32Array(12);
  const mineW = new Float64Array(12);
  let mineN = 0;
  /** The place's bones and weights (the last hit's three vertices, by how near each is) into mine*. */
  const mineAt = () => {
    mineN = 0;
    for (const [v, f] of [[H.i0, H.w0], [H.i1, H.w1], [H.i2, H.w2]]) {
      for (let k = 0; k < 4; k++) {
        const b = joints[v * 4 + k];
        const w = weights[v * 4 + k] * f;
        if (w <= 0) continue;
        let m = 0;
        while (m < mineN && mineB[m] !== b) m++;
        if (m === mineN) {
          mineB[m] = b;
          mineW[m] = 0;
          mineN++;
        }
        mineW[m] += w;
      }
    }
  };
  /** How much of the place moves with bone q. */
  const share = (q) => {
    let t = 0;
    for (let m = 0; m < mineN; m++) if (together(mineB[m], q)) t += mineW[m];
    return Math.min(1, t);
  };
  /** Rays j0..j1 of the set from point p around normal g (both set), the set turned by r: what they found shut. */
  const shut = (px, py, pz, j0, j1, r) => {
    // a frame around g (Frisvad's)
    const [gx, gy, gz] = g;
    let tx, ty, tz, bx, by, bz;
    if (gz < -0.9999999) [tx, ty, tz, bx, by, bz] = [0, -1, 0, -1, 0, 0];
    else {
      const a = 1 / (1 + gz);
      const b = -gx * gy * a;
      [tx, ty, tz, bx, by, bz] = [1 - gx * gx * a, b, -gx, b, 1 - gy * gy * a, -gy];
    }
    const lift = aoFar * 1e-3;
    aoRay.origin.set(px + gx * lift, py + gy * lift, pz + gz * lift);
    let sum = 0;
    for (let j = j0; j < j1; j++) {
      const u = hammer[j][0];
      const v = (hammer[j][1] + r) % 1;
      const s = Math.sqrt(u);
      const [cx, cy, cz] = [s * Math.cos(2 * Math.PI * v), s * Math.sin(2 * Math.PI * v), Math.sqrt(1 - u)];
      aoRay.direction.set(tx * cx + bx * cy + gx * cz, ty * cx + by * cy + gy * cz, tz * cx + bz * cy + gz * cz);
      count.aoRays++;
      let [near, left] = [0, 1];
      for (let t = 0; t < AO_TRIES && left > 0; t++) {
        const hit = bvh.raycastFirst(aoRay, THREE.DoubleSide, near, aoFar);
        if (!hit) break;
        const f = bone ? share(boneOf(hit.face.a, hit.face.b, hit.face.c)) : 1;
        sum += left * f * (1 - hit.distance / aoFar);
        left *= 1 - f;
        near = hit.distance + aoFar * 1e-4;
      }
    }
    return sum;
  };
  /** The heavy model's smooth normal (no normal map) at the last hit into g, turned to face d. */
  const smoothAt = (d) => {
    if (nor) for (let k = 0; k < 3; k++) g[k] = nor[H.i0 * 3 + k] * H.w0 + nor[H.i1 * 3 + k] * H.w1 + nor[H.i2 * 3 + k] * H.w2;
    if (!nor || !(g[0] || g[1] || g[2])) {
      edges();
      g[0] = e1[1] * e2[2] - e1[2] * e2[1];
      g[1] = e1[2] * e2[0] - e1[0] * e2[2];
      g[2] = e1[0] * e2[1] - e1[1] * e2[0];
    }
    unit(g);
    if (g[0] * d[0] + g[1] * d[1] + g[2] * d[2] < 0) for (let k = 0; k < 3; k++) g[k] = -g[k];
  };

  const kept = {};
  const texel = (x, y) => {
    sums.fill(0);
    let got = 0;
    let [aoSum, aoN] = [0, 0];
    const turnBy = ao ? hash(y * size + x) : 0;
    let [missed, behind, behindLeft, steep] = [0, 0, 0, 0, 0];
    for (let s = 0; s < SUB * SUB; s++) {
      const sx = x * SUB + (s % SUB);
      const sy = y * SUB + ((s / SUB) | 0);
      const f = tri[sy * fine + sx] - 1;
      if (f < 0) continue;
      const L = f * 3 * LIGHT;
      const [u0, v0] = [light[L + 13], light[L + 14]];
      const [u1, v1] = [light[L + LIGHT + 13] - u0, light[L + LIGHT + 14] - v0];
      const [u2, v2] = [light[L + 2 * LIGHT + 13] - u0, light[L + 2 * LIGHT + 14] - v0];
      const [u, v] = [(sx + 0.5) / fine - u0, (sy + 0.5) / fine - v0];
      const D = u1 * v2 - u2 * v1;
      const b = (u * v2 - u2 * v) / D;
      const c = (u1 * v - u * v1) / D;
      const a = 1 - b - c;
      const mix = (k) => light[L + k] * a + light[L + LIGHT + k] * b + light[L + 2 * LIGHT + k] * c;
      const [px, py, pz] = [mix(0), mix(1), mix(2)];
      const d = [mix(3), mix(4), mix(5)];
      unit(d);
      const look = (times) => {
        if (!cast(px, py, pz, d[0], d[1], d[2], times * reach)) return false;
        heavyNormal();
        turn(f, a, b, c);
        return true;
      };
      const inner = inside[y * size + x] === 1; // its four neighbours lie on islands too
      let met = look(1);
      let colourFromFirst = false;
      if (met && backs && T[2] < 0) {
        behind = 1;
        Object.assign(kept, H);
        const [t0, t1, t2] = T;
        if (look(3) && T[2] > 0) colourFromFirst = !inner; // longer rays met other parts at the islands' edges
        else {
          Object.assign(H, kept);
          [T[0], T[1], T[2]] = [t0, t1, t2];
          behindLeft = 1;
        }
      } else if (!met && !normalOnly && inner) {
        missed = 1;
        for (let k = 3; !met && (k === 3 || (k / 2) * reach < far); k *= 2) met = look(k);
      }
      if (!met) continue;
      if (T[2] < TILT) {
        const q = Math.sqrt(1 - TILT * TILT) / Math.max(1e-6, Math.hypot(T[0], T[1]));
        T[0] *= q;
        T[1] *= q;
        T[2] = TILT;
        steep = 1;
      }
      for (let k = 0; k < 3; k++) sums[k] += T[k];
      got++;
      if (ao) {
        if (colourFromFirst) Object.assign(H, kept); // the place the colour is read from
        smoothAt(d);
        const [hx, hy, hz] = [0, 1, 2].map((k) => pos[H.i0 * 3 + k] * H.w0 + pos[H.i1 * 3 + k] * H.w1 + pos[H.i2 * 3 + k] * H.w2);
        const per = AO_RAYS / (SUB * SUB);
        if (bone) mineAt();
        aoSum += per - shut(hx, hy, hz, s * per, (s + 1) * per, turnBy);
        aoN += per;
      }
      if (normalOnly) continue;
      if (colourFromFirst) Object.assign(H, kept);
      colourAt();
    }
    count.missed += missed;
    if (missed && !got) count.missedLeft++; // no ray of its met anything: its neighbours' value
    count.behind += behind;
    count.behindLeft += behindLeft;
    count.steep += steep;
    if (!got) return;
    const i = (size - 1 - y) * size + x; // the picture's rows run from the top, the UVs' from the bottom
    maps.valid[i] = 1;
    for (let k = 0; k < 3; k++) maps.normal[i * 3 + k] = byte((sums[k] / got) * 0.5 + 0.5);
    if (maps.occlusion) maps.occlusion.fill(byte(aoSum / aoN), i * 3, i * 3 + 3); // linear, as glTF reads it
    if (normalOnly) return;
    for (let k = 0; k < 3; k++) maps.baseColor[i * 3 + k] = gamma(sums[4 + k] / got);
    maps.metallicRoughness[i * 3 + 1] = byte(sums[7] / got);
    maps.metallicRoughness[i * 3 + 2] = byte(sums[8] / got);
    if (maps.emissive) for (let k = 0; k < 3; k++) maps.emissive[i * 3 + k] = gamma(sums[9 + k] / got);
  };

  for (;;) {
    const y0 = Atomics.add(next, 0, 1) * BAND;
    if (y0 >= size) break;
    for (let y = y0; y < Math.min(size, y0 + BAND); y++) for (let x = 0; x < size; x++) texel(x, y);
  }
  parentPort.postMessage(count);
}

// ---------------------------------------------------------------- the main thread

/** The heavy model in Blender's axes (Z up), its parts in one, what its materials hold beside. */
async function heavyModel(highPath, { shift = [0, 0, 0], normalOnly, meshSkin, rgba }) {
  const { NodeIO } = await import("@gltf-transform/core");
  const { ALL_EXTENSIONS } = await import("@gltf-transform/extensions");
  const sharp = (await import("sharp")).default;
  const doc = await new NodeIO().registerExtensions(ALL_EXTENSIONS).read(highPath);
  const parts = [];
  for (const node of doc.getRoot().listNodes()) {
    for (const prim of node.getMesh()?.listPrimitives() ?? []) if (prim.getMode() === 4) parts.push([prim, node.getWorldMatrix(), node]);
  }
  const corners = (p) => (p.getIndices() ?? p.getAttribute("POSITION")).getCount();
  const nv = parts.reduce((s, [p]) => s + p.getAttribute("POSITION").getCount(), 0);
  const ni = parts.reduce((s, [p]) => s + corners(p), 0);
  if (!ni) throw new Error("no meshes to bake");
  const has = (name) => parts.some(([p]) => p.getAttribute(name));

  const pixels = new Map();
  const picture = async (texture, info, alpha = false) => {
    if (!texture) return null;
    const key = alpha ? info : texture; // The same image can also supply an RGB-only slot.
    if (!pixels.has(key)) {
      // the numbers as they are: a colour profile would bend the normals
      const image = sharp(texture.getImage(), { ignoreIcc: true, limitInputPixels: false });
      const { data, info: i } = await (alpha ? image.ensureAlpha() : image.removeAlpha())
        .toColourspace("srgb").raw().toBuffer({ resolveWithObject: true });
      const held = shared(Uint8Array, data.length);
      held.set(data);
      pixels.set(key, { data: held, w: i.width, h: i.height });
    }
    return { ...pixels.get(key), wrapS: info.getWrapS(), wrapT: info.getWrapT() };
  };
  const mats = [];
  const matOf = new Map();
  const material = async (m) => {
    if (matOf.has(m)) return matOf.get(m);
    matOf.set(m, mats.length);
    const colour = m && !normalOnly;
    mats.push({ // a part with no material: glTF's default one, metalness 1 and roughness 1
      factor: m && !rgba ? m.getBaseColorFactor().slice(0, 3) : [1, 1, 1],
      rough: m ? m.getRoughnessFactor() : 1,
      metal: m ? m.getMetallicFactor() : 1,
      glow: m ? m.getEmissiveFactor() : [0, 0, 0],
      base: colour ? await picture(m.getBaseColorTexture(), m.getBaseColorTextureInfo(), rgba) : null,
      mr: colour ? await picture(m.getMetallicRoughnessTexture(), m.getMetallicRoughnessTextureInfo()) : null,
      glowMap: colour ? await picture(m.getEmissiveTexture(), m.getEmissiveTextureInfo()) : null,
      normal: m ? await picture(m.getNormalTexture(), m.getNormalTextureInfo()) : null,
      normalScale: m ? m.getNormalScale() : 1,
    });
    return matOf.get(m);
  };

  const pos = shared(Float32Array, nv * 3);
  const index = shared(Uint32Array, ni);
  const nor = has("NORMAL") ? shared(Float32Array, nv * 3) : null; // a part without keeps zeros: flat there
  const uvs = has("TEXCOORD_0") ? shared(Float32Array, nv * 2) : null;
  const opacity = rgba && has("COLOR_0") ? shared(Float32Array, nv).fill(1) : null;
  const colours = !normalOnly && has("COLOR_0") ? shared(Float32Array, nv * 3).fill(1) : null;
  const owner = shared(Uint16Array, nv);
  // A moving model's parts (P.meshSkin, a mesh's skin by its index: the copy read here has lost its nodes' skins):
  // each vertex's bone, the joint that moves it most, or a part's own node's nearest joint above it; -1 none.
  const root = doc.getRoot();
  const allNodes = root.listNodes();
  const parentOf = new Int32Array(allNodes.length).fill(-1);
  allNodes.forEach((n, i) => n.listChildren().forEach((c) => (parentOf[allNodes.indexOf(c)] = i)));
  const skins = root.listSkins();
  const isJoint = new Uint8Array(allNodes.length);
  for (const sk of skins) for (const j of sk.listJoints()) isJoint[allNodes.indexOf(j)] = 1;
  const bone = meshSkin ? shared(Int32Array, nv).fill(-1) : null;
  const joints = meshSkin ? shared(Int32Array, nv * 4).fill(-1) : null; // the four that move it, and how much
  const weights = meshSkin ? shared(Float32Array, nv * 4) : null;
  const M = new THREE.Matrix4();
  const N = new THREE.Matrix3();
  const q = new THREE.Vector3();
  const el = [0, 0, 0, 0];
  const low = [Infinity, Infinity, Infinity];
  const high = [-Infinity, -Infinity, -Infinity];
  let [v0, i0] = [0, 0];
  for (const [prim, matrix, node] of parts) {
    const [P, B, U, K] = ["POSITION", "NORMAL", "TEXCOORD_0", "COLOR_0"].map((name) => prim.getAttribute(name));
    const skin = bone ? skins[meshSkin[root.listMeshes().indexOf(node.getMesh())] ?? -1] : null;
    const [J, W] = skin ? [prim.getAttribute("JOINTS_0"), prim.getAttribute("WEIGHTS_0")] : [null, null];
    const jointNodes = skin ? skin.listJoints().map((j) => allNodes.indexOf(j)) : [];
    let above = -1; // a part no skin moves goes with the joint it hangs from
    for (let k = allNodes.indexOf(node); bone && k >= 0; k = parentOf[k]) if (isJoint[k]) { above = k; break; }
    const jw = [0, 0, 0, 0];
    const id = await material(prim.getMaterial());
    M.fromArray(matrix);
    N.getNormalMatrix(M);
    for (let i = 0; i < P.getCount(); i++) {
      const w = v0 + i;
      q.fromArray(P.getElement(i, el)).applyMatrix4(M);
      [q.x, q.y, q.z].forEach((c, k) => {
        low[k] = Math.min(low[k], c);
        high[k] = Math.max(high[k], c);
      });
      pos[w * 3] = q.x + shift[0]; // glTF's Y up is Blender's Z
      pos[w * 3 + 1] = -(q.z + shift[2]);
      pos[w * 3 + 2] = q.y + shift[1];
      if (B) {
        q.fromArray(B.getElement(i, el)).applyMatrix3(N).normalize();
        nor[w * 3] = q.x;
        nor[w * 3 + 1] = -q.z;
        nor[w * 3 + 2] = q.y;
      }
      if (U) {
        U.getElement(i, el);
        uvs[w * 2] = el[0];
        uvs[w * 2 + 1] = el[1];
      }
      if (K && colours) {
        K.getElement(i, el);
        if (opacity && K.getElementSize() === 4) opacity[w] = el[3];
        for (let k = 0; k < 3; k++) colours[w * 3 + k] = el[k];
      }
      owner[w] = id;
      if (!bone) continue;
      bone[w] = joints[w * 4] = above;
      weights[w * 4] = 1;
      if (J && W) {
        J.getElement(i, el);
        W.getElement(i, jw);
        const sum = jw[0] + jw[1] + jw[2] + jw[3];
        if (sum > 0) {
          let best = 0;
          for (let k = 0; k < 4; k++) {
            if (jw[k] > jw[best]) best = k;
            joints[w * 4 + k] = jw[k] > 0 ? (jointNodes[el[k]] ?? above) : -1;
            weights[w * 4 + k] = jw[k] / sum;
          }
          bone[w] = joints[w * 4 + best];
        }
      }
    }
    const I = prim.getIndices();
    const n = corners(prim);
    for (let i = 0; i < n; i++) index[i0 + i] = v0 + (I ? I.getScalar(i) : i);
    if (M.determinant() < 0) for (let i = i0; i + 2 < i0 + n; i += 3) [index[i + 1], index[i + 2]] = [index[i + 2], index[i + 1]]; // mirrored: its faces turn over
    v0 += P.getCount();
    i0 += n;
  }

  return { pos, index, nor, uvs, colours, opacity, mats, owner: mats.length > 1 ? owner : null, bone, joints, weights, parentOf: bone ? parentOf : null, extent: Math.max(...high.map((h, k) => h - low[k])) || 1,
    diagonal: Math.hypot(...high.map((h, k) => h - low[k])) || 1 };
}

/** MikkTSpace's, a corner each, as Blender and the engines make them for a normal map; null when none is needed. */
async function tangents({ pos, index, nor, uvs, mats }) {
  if (!mats.some((m) => m.normal) || !nor || !uvs) return null;
  const { generateTangents } = await import("mikktspace");
  const count = index.length;
  const [p, n, u] = [new Float32Array(count * 3), new Float32Array(count * 3), new Float32Array(count * 2)];
  for (let i = 0; i < count; i++) {
    const v = index[i];
    for (let k = 0; k < 3; k++) {
      p[i * 3 + k] = pos[v * 3 + k];
      n[i * 3 + k] = nor[v * 3 + k];
    }
    u[i * 2] = uvs[v * 2];
    u[i * 2 + 1] = 1 - uvs[v * 2 + 1];
  }
  const held = shared(Float32Array, count * 4);
  held.set(generateTangents(p, n, u));
  return held;
}

/** Which light triangle each sub-texel's centre lies in, counted from 1. */
function raster(light, fine) {
  const tri = shared(Int32Array, fine * fine);
  for (let f = 0; f < light.length / LIGHT / 3; f++) {
    const o = f * 3 * LIGHT + 13;
    const x = [0, 1, 2].map((k) => light[o + k * LIGHT] * fine - 0.5);
    const y = [0, 1, 2].map((k) => light[o + k * LIGHT + 1] * fine - 0.5);
    const D = (x[1] - x[0]) * (y[2] - y[0]) - (x[2] - x[0]) * (y[1] - y[0]);
    if (!D) continue;
    const turned = Math.sign(D);
    for (let j = Math.max(0, Math.ceil(Math.min(...y))); j <= Math.min(fine - 1, Math.floor(Math.max(...y))); j++) {
      let [from, to] = [-Infinity, Infinity]; // the row's stretch inside all three edges
      for (let k = 0; k < 3; k++) {
        const n = (k + 1) % 3;
        const ex = (x[n] - x[k]) * turned;
        const ey = (y[n] - y[k]) * turned;
        const c = ex * (j - y[k]) + ey * x[k];
        if (ey > 0) to = Math.min(to, c / ey);
        else if (ey < 0) from = Math.max(from, c / ey);
        else if (ex * (j - y[k]) < 0) to = -Infinity;
      }
      for (let i = Math.max(0, Math.ceil(from)); i <= Math.min(fine - 1, Math.floor(to)); i++) tri[j * fine + i] = f + 1;
    }
  }
  return tri;
}

/** The islands' edges grow `margin` texels outwards, so mip-maps don't bleed the background in; what is left empty on an
 *  island itself is filled to the end (`island`; not for a normal map alone: flat there, it changes nothing). Beyond: flat
 *  and black. */
function pad(maps, size, margin, island) {
  const names = Object.keys(maps).filter((k) => k !== "valid");
  const valid = Uint8Array.from(maps.valid);
  const beside = (i, found) => {
    const x = i % size;
    if (x) found(i - 1);
    if (x < size - 1) found(i + 1);
    if (i >= size) found(i - size);
    if (i < size * (size - 1)) found(i + size);
  };
  let ring = [];
  for (let i = 0; i < valid.length; i++) {
    let near = false;
    if (!valid[i]) beside(i, (j) => (near ||= valid[j] === 1));
    if (near) ring.push(i);
  }
  for (let step = 0; ring.length; step++) {
    if (step >= margin) ring = island ? ring.filter((i) => island[i]) : [];
    for (const i of ring) {
      const x = i % size;
      const y = (i / size) | 0;
      for (const name of names) {
        const m = maps[name];
        const channels = m.length / valid.length;
        for (let k = 0; k < channels; k++) {
          let [s, c] = [0, 0];
          for (let Y = Math.max(0, y - 1); Y <= Math.min(size - 1, y + 1); Y++) {
            for (let X = Math.max(0, x - 1); X <= Math.min(size - 1, x + 1); X++) {
              if (!valid[Y * size + X]) continue;
              const offset = (Y * size + X) * channels;
              const weight = channels === 4 && k < 3 ? m[offset + 3] : 1;
              s += m[offset + k] * weight;
              c += weight;
            }
          }
          m[i * channels + k] = c ? Math.round(s / c) : 0;
        }
      }
    }
    for (const i of ring) valid[i] = 1;
    const more = new Set();
    for (const i of ring) beside(i, (j) => valid[j] || more.add(j));
    ring = [...more];
  }
  for (let i = 0; i < valid.length; i++) {
    if (valid[i]) continue;
    maps.normal.set([128, 128, 255], i * 3);
    if (maps.occlusion) maps.occlusion.fill(255, i * 3, i * 3 + 3);
  }
  // Extend RGB into the transparent border for mipmaps, never the alpha itself.
  const base = maps.baseColor;
  if (base?.length === valid.length * 4) {
    for (let i = 0; i < valid.length; i++) valid[i] = base[i * 4 + 3] > 0;
    const spread = (i, j, next) => {
      if (valid[j]) return;
      valid[j] = 1;
      base.copyWithin(j * 4, i * 4, i * 4 + 3);
      next.push(j);
    };
    for (let i = 0; i < valid.length; i++) {
      if (base[i * 4 + 3]) beside(i, (j) => spread(i, j, ring));
    }
    for (let step = 1; step < margin && ring.length; step++) {
      const next = [];
      for (const i of ring) beside(i, (j) => spread(i, j, next));
      ring = next;
    }
  }
}

async function main() {
  const t0 = Date.now();
  const passes = {};
  let t = t0;
  const lap = (name) => {
    passes[name] = +((Date.now() - t) / 1000).toFixed(2);
    t = Date.now();
  };
  const [highPath, dir, settings] = process.argv.slice(2);
  const P = JSON.parse(settings ?? "{}");
  const size = P.size ?? 2048;
  const normalOnly = !!P.normalOnly;
  const info = JSON.parse(readFileSync(path.join(dir, "light.json"), "utf8"));
  // staticGeometry is set only by the worker's gated forBake path.
  const native = P.staticGeometry === true && process.env.PW_GAME_GEOMETRY === "1";
  const rgba = native && P.rgba === true;
  const heavy = await heavyModel(highPath, { ...P, rgba });
  lap("heavy");
  if (native && (normalOnly === !!P.ao || heavy.bone)) throw new Error("invalid static bake mode");
  if (native && ![512, 1024, 2048, 4096].includes(size)) throw new Error("invalid static bake resolution");
  // For a single emissive map keep its factor in glTF, avoiding quantization of dim channels.
  const rawEmission = native && heavy.mats.length === 1 && !!heavy.mats[0].glowMap && heavy.mats[0].glow.some(x => x > 0);
  if (rawEmission) heavy.mats[0].glow = [1, 1, 1];
  const bvh = native ? null : new MeshBVH(geometry(heavy), { useSharedArrayBuffer: true, maxLeafTris: 4 }); // sorts heavy.index
  lap("tree");
  heavy.tang = await tangents(heavy);
  lap("tangents");
  const raw = readFileSync(path.join(dir, "light.f32"));
  const light = shared(Float32Array, raw.length / 4);
  new Uint8Array(light.buffer).set(raw);
  const fine = size * SUB;
  const tri = raster(light, fine);
  const [island, full, inside] = [new Uint8Array(size * size), new Uint8Array(size * size), shared(Uint8Array, size * size)];
  for (let i = 0; i < full.length; i++) {
    const at = ((i / size) | 0) * SUB * fine + (i % size) * SUB;
    let on = 0;
    for (let s = 0; s < SUB * SUB; s++) on += tri[at + ((s / SUB) | 0) * fine + (s % SUB)] ? 1 : 0;
    full[i] = on === SUB * SUB ? 1 : 0;
    island[(size - 1 - ((i / size) | 0)) * size + (i % size)] = on ? 1 : 0; // the picture's rows
  }
  for (let y = 1; y < size - 1; y++) {
    for (let x = 1; x < size - 1; x++) {
      const i = y * size + x;
      inside[i] = full[i] & full[i - 1] & full[i + 1] & full[i - size] & full[i + size];
    }
  }
  lap("raster");
  const maps = { normal: shared(Uint8Array, size * size * 3), valid: shared(Uint8Array, size * size) };
  if (!normalOnly) {
    maps.baseColor = shared(Uint8Array, size * size * (rgba ? 4 : 3));
    maps.metallicRoughness = shared(Uint8Array, size * size * 3);
    if (heavy.mats.some((m) => m.glow.some((x) => x > 0))) maps.emissive = shared(Uint8Array, size * size * 3);
  }
  if (P.ao) maps.occlusion = shared(Uint8Array, size * size * 3);
  const job = { ...heavy, light, size, reach: info.reach * heavy.extent, backs: !!P.backs, normalOnly, maps, tri, inside, far: (P.far ?? 0) * heavy.extent,
    bvh: native ? null : MeshBVH.serialize(bvh, { cloneBuffers: false }), ao: !!P.ao, aoFar: (P.ao || 0) * heavy.diagonal };
  const next = shared(Int32Array, 1);
  const threads = P.threads ?? Math.min(os.availableParallelism(), 16);
  const counts = native
    ? (await import("node:module")).createRequire(import.meta.url)("../native/bake/bake.node")({ ...job, threads })
    : await Promise.all(Array.from({ length: threads }, () => new Promise((done, failed) => {
    const w = new Worker(fileURLToPath(import.meta.url), { workerData: { job, next } });
    w.on("message", done);
    w.on("error", failed);
    w.on("exit", () => failed(new Error("a baking thread stopped early"))); // after its message this changes nothing
  })));
  const sum = (k) => counts.reduce((s, c) => s + c[k], 0);
  lap("rays");
  pad(maps, size, info.margin, normalOnly && !native ? null : island);
  lap("margin");
  const sharp = (await import("sharp")).default;
  const names = Object.keys(maps).filter((k) => k !== "valid");
  await Promise.all(names.map((k) => sharp(Buffer.from(maps[k].buffer), { raw: { width: size, height: size, channels: maps[k].length / (size * size) } })
    .png({ compressionLevel: 3 }).toFile(path.join(dir, `${k}.png`))));
  lap("png");
  console.log(JSON.stringify({ bake: {
    size, normalOnly, by: "bake.mjs", raysPerTexel: SUB * SUB, rays: sum("rays"), threads, reachPct: info.reach * 100, overlappedFaces: info.overlapped,
    missedTexels: [sum("missed"), sum("missedLeft")], behindTexels: [sum("behind"), sum("behindLeft")],
    steepPct: +((100 * sum("steep")) / (size * size)).toFixed(3), seconds: +((Date.now() - t0) / 1000).toFixed(1),
    ...(native && { engine: "embree4", rawEmission }), glow: !!maps.emissive, ao: P.ao || 0, aoRays: sum("aoRays"), passes,
  } }));
}

if (isMainThread) await main();
else work(workerData);
