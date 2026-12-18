// A plane below two ceilings. Every sample must see the nearer ceiling,
// with linear distance falloff along its own Hammersley direction.
const assert = require("node:assert/strict");
const bake = require("./bake.node");
const size = 32, pixels = size * size;
const rgb = () => new Uint8Array(new SharedArrayBuffer(3 * pixels));
const maps = { valid: new Uint8Array(pixels), normal: rgb(), baseColor: rgb(), metallicRoughness: rgb(), occlusion: rgb() };
const corner = (x,y) => [x,y,0, 0,0,1, 0,0,1, 1,0,0,1, x,y];
const job = {
  size, threads: 2, reach: .01, far: .1, backs: true, aoFar: 1,
  pos: new Float32Array([0,.08,.04].flatMap(z => [-5,-5,z, 10,-5,z, -5,10,z])),
  index: new Uint32Array([0,1,2,3,4,5,6,7,8]),
  light: new Float32Array([...corner(0,0), ...corner(2,0), ...corner(0,2)]),
  tri: new Int32Array(4*pixels).fill(1), inside: new Uint8Array(pixels).fill(1),
  mats: [{factor:[1,0,0], glow:[0,0,0], normalScale:1, rough:1, metal:.5}], maps,
};
const stats = bake(job);
const sum = k => stats.reduce((s,c) => s+c[k],0);
assert.equal(sum("rays"),4*pixels);
assert.equal(sum("aoRays"),32*pixels);
const normalMaps = {valid: new Uint8Array(pixels), normal: rgb()};
const transfer = bake({...job, normalOnly:true, aoFar:0, maps:normalMaps});
assert.equal(transfer.reduce((s,c) => s+c.rays,0),4*pixels);
assert(transfer.every(c => c.aoRays === 0));
assert.deepEqual(normalMaps.normal,maps.normal);
assert.deepEqual(normalMaps.valid,maps.valid);
assert.throws(() => bake({...job, normalOnly:true, maps:normalMaps}),/ray settings/);
let open = 0;
for (let j=0;j<32;j++) open += (.04-.001)/Math.sqrt(1-(j+.5)/32);
assert(maps.occlusion.every(v => v===Math.round(open*255/32)));
for (const [map,expected] of [[maps.normal,[128,128,255]], [maps.baseColor,[255,0,0]], [maps.metallicRoughness,[0,255,128]]])
  assert(map.every((v,i) => v===expected[i%3]));
assert.throws(() => bake({...job,index:new Uint32Array([9,0,1])}),/vertex index/);
const glowMap = { data: Uint8Array.of(255,128,64), w:1, h:1, wrapS:10497, wrapT:10497 };
const emissive = { ...job, mats:[{...job.mats[0], factor:[0,0,0], glow:[1,1,1], glowMap}],
  uvs:new Float32Array(18), maps:{...maps, emissive:rgb()} };
bake(emissive);
assert(emissive.maps.baseColor.every(v => v===0));
assert(emissive.maps.emissive.every((v,i) => v===[255,128,64][i%3]));
assert.throws(() => bake({...emissive,uvs:null}),/emission UVs/);
assert.throws(() => bake({...emissive,maps}),/emission output/);
console.log("Emission on black, UVs and output passed");
console.log("Embree static bake: closest hit, falloff, samples, maps and bounds passed");

// Halfway between opaque red and transparent black. Straight RGB must stay red.
const edge = { ...glowMap, w:2, data:Uint8Array.of(255,0,0,255, 0,0,0,0) };
const alphaJob = { ...job, mats:[{...job.mats[0], factor:[1,1,1], base:edge}],
  uvs:new Float32Array(18).fill(.5), maps:{...maps,baseColor:new Uint8Array(4*pixels)} };
bake(alphaJob);
assert(alphaJob.maps.baseColor.every((v,i) => v===[255,0,0,128][i%4]));
bake({...alphaJob,opacity:new Float32Array(9).fill(.5)});
assert(alphaJob.maps.baseColor.every((v,i) => v===[255,0,0,64][i%4]));
assert.throws(() => bake({...alphaJob,maps}), /invalid bake buffer/);
console.log("Straight RGBA, bilinear filtering, vertex opacity and buffer sizes passed");
