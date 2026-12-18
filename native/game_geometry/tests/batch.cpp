#include "../core.hpp"
#include <cassert>
using namespace core;

// Two separated closed octahedra, each with a split edge at the facing tip.
// Closing either split while extending the tip is safe against the old mesh.
// Together the two new cones intersect strictly inside the gap.
Id addShell(Mesh &m, float sign) {
  Id a = Id(m.x.size());
  for (XYZ p : {XYZ{0, 0, .5f}, XYZ{.25f, 0, .625f}, XYZ{.5f, 0, .75f},
                XYZ{0, .5f, .75f}, XYZ{-.5f, 0, .75f}, XYZ{0, -.5f, .75f},
                XYZ{0, 0, 1}}) {
    p[2] *= sign;
    m.x.push_back(p);
  }
  for (Face h : {Face{0, 1, 3}, Face{1, 2, 3}, Face{0, 3, 4}, Face{0, 4, 5},
                 Face{0, 5, 1}, Face{1, 5, 2}, Face{6, 3, 2}, Face{6, 4, 3},
                 Face{6, 5, 4}, Face{6, 2, 5}}) {
    if (sign > 0)
      swap(h[1], h[2]);
    for (auto &v : h)
      v += a;
    m.f.push_back(h);
  }
  return a;
}

int main() {
  Mesh s;
  Id a = addShell(s, -1), b = addShell(s, 1);
  s.locked.resize(s.x.size());
  s.init(16);
  vector<Proposal> p(2);
  for (Id i : {0u, 1u}) {
    auto &r = p[i];
    r.a = i ? b : a;
    r.b = r.a + 1;
    r.point = {0, 0, i ? -.125f : .125f};
    r.key = {1., r.a};
    r.ok = s.link(r.a, r.b, r) && s.valid(r.a, r.b, r.point, r);
    assert(r.ok);
    r.bound();
  }
  Conflicts index(p, 2);
  assert(!index.blocked(p[0]) && index.blocked(p[1]));
  p[1].key.cost = .5;
  assert(index.blocked(p[0]) && !index.blocked(p[1]));
  p[0].point = {0, 0, -.25f};
  assert(s.valid(a, a + 1, p[0].point, p[0]));
  p[0].bound();
  Conflicts clear(p, 2);
  assert(!clear.blocked(p[0]) && !clear.blocked(p[1]));
}
