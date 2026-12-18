#include "../core.hpp"
#include <cassert>
#include <random>
using namespace core;

Edit makeEdit(const Mesh &s, Face f) {
  Edit e{0, f};
  e.changed = true;
  e.t = s.tri(f);
  for (Id v : f)
    e.box.add(s.x[v]);
  e.preparePlane();
  return e;
}

int main() {
  Mesh s;
  s.x = {{0, 0, 0}, {1, 0, 0}, {0, 1, 0}, {.5f, 0, 0},
         {0, 0, 1}, {0, 0, 0}, {1, 0, 0}, {0, -1, 0}};
  s.locked.resize(s.x.size());
  auto a = makeEdit(s, {0, 1, 2});
  auto check = [&](Face h) {
    auto t = s.tri(h);
    bool result = s.contact(a, h, t);
    assert(result == s.intersects(a.ids, a.t, h, t));
    return result;
  };
  assert(check({0, 3, 4})); // shared ray
  assert(check({0, 1, 2}));
  assert(!check({0, 1, 7}));
  assert(check({5, 6, 7}));
  for (int v : {0, 1, 5, 6})
    s.locked[v] = Mesh::seam;
  assert(!check({5, 6, 7}));
  s.locked.assign(8, 0);
  // The legacy predicate conservatively reports a contact even though
  // a one-sided projection could separate this coplanar pair.
  s.x = {{.75f, -.875f, 0},
         {.375f, -.75f, 0},
         {-1, -.625f, 0},
         {.5f, -.25f, 0},
         {},
         {-.25f, 0, 0}};
  a = makeEdit(s, {0, 1, 2});
  assert(check({3, 1, 5}));
  mt19937 gen(44);
  for (int trial = 0; trial < 50000; ++trial) {
    for (auto &p : s.x) {
      for (float &v : p)
        v = float(int(gen() % 17) - 8) / 8;
      if (trial % 3 == 0)
        p[2] = 0;
      else if (trial % 3 == 1)
        p[2] *= 0x1p-42f;
    }
    a = makeEdit(s, {0, 1, 2});
    if (sq(a.plane))
      for (Face h : {Face{3, 4, 5}, Face{3, 1, 5}, Face{0, 3, 1}})
        if (sq(s.tri(h).normal()))
          check(h);
  }

  // DFS visits the low-x contact first. The high-x edit nevertheless
  // has priority. Check both priority and propagation across leaf changes.
  Mesh m;
  for (Id i = 0; i < 32; ++i) {
    float x = float(i);
    Id k = Id(m.x.size());
    m.x.insert(m.x.end(), {{x, 0, 0}, {x + .5f, 0, 0}, {x, .5f, 0}});
    m.f.push_back({k, k + 1, k + 2});
  }
  m.count = Id(m.f.size());
  m.indexFaces();
  for (float x : {31.f, 0.f}) {
    Id k = Id(m.x.size());
    m.x.insert(m.x.end(), {{x, 0, 0}, {x + .5f, 0, 0}, {x, .5f, 0}});
    m.edits.push_back(makeEdit(m, {k, k + 1, k + 2}));
  }
  m.locked.resize(m.x.size());
  assert(m.search(none, none, 2) && m.blocker == 31);
  m.f[31][0] = none;
  m.refitPath(31);
  assert(m.tree.front().box.hi[0] == 30.5f);
  m.blocker = none;
  assert(m.search(none, none, 2) && m.blocker == 0);
}
