#include "../core.hpp"
#include <cassert>
using namespace core;

Mesh simplify(Id workers) {
  Mesh s;
  // Closed disjoint octahedra. Smaller copies have strictly cheaper edges.
  for (int i = 0; i < 4; ++i) {
    Id base = Id(s.x.size());
    float r = i < 2 ? .125f : .0625f;
    float center = -.75f + .5f * i;
    for (XYZ p : {XYZ{r, 0, 0}, XYZ{0, r, 0}, XYZ{-r, 0, 0}, XYZ{0, -r, 0},
                  XYZ{0, 0, r}, XYZ{0, 0, -r}}) {
      p[0] += center;
      s.x.push_back(p);
    }
    for (Id j = 0; j < 4; ++j) {
      Id u = base + j, v = base + (j + 1) % 4;
      s.f.push_back({u, v, base + 4});
      s.f.push_back({v, u, base + 5});
    }
  }
  s.locked.resize(s.x.size());
  s.init(28, true);
  assert(s.slot.empty());
  s.simplifyBatches(28, workers, s.frozenRing());
  assert(s.count == 28 && s.bulkAccepted == 2);
  for (Id i = 0; i < 12; ++i)
    assert(s.representative[i] == i);
  for (Id i = 0; i < s.tree.size(); ++i) {
    Box old = s.tree[i].box;
    s.refit(i);
    assert(old.lo == s.tree[i].box.lo && old.hi == s.tree[i].box.hi);
  }
  return s;
}

int main() {
#ifdef __linux__
  assert(quotaLimit(20, -1, 100000) == 20);
  assert(quotaLimit(20, 50000, 100000) == 1);
  assert(quotaLimit(20, 250000, 100000) == 2);
  assert(quotaLimit(4, 800000, 100000) == 4);
#endif
  {
    // A small fan count also serializes refit, even with many tree ranges.
    const unsigned participants = poolLimit(2);
    Team team(participants);
    auto caller = this_thread::get_id();
    for (Id n : {Team::serialLimit, Team::serialLimit + 1, Id(1)}) {
      vector<int> visits(513);
      team.candidates(n);
      team.run(Id(visits.size()), 1, [&](Id first, Id last) {
        if (n <= Team::serialLimit) {
          assert(this_thread::get_id() == caller);
          assert(first == 0 && last == visits.size());
        } else if (participants > 1) {
          assert(last == first + 1);
        }
        for (Id i = first; i < last; ++i)
          ++visits[i];
      });
      assert(all_of(visits.begin(), visits.end(), [](int v) { return v == 1; }));
    }
  }
  assert(Mesh::band(0.) < Mesh::band(numeric_limits<double>::denorm_min()));
  assert(Mesh::band(.5) == Mesh::band(nextafter(1., 0.)));
  assert(Mesh::band(.5) < Mesh::band(1.));
  Mesh a = simplify(2), b = simplify(20);
  assert(a.f == b.f && a.x == b.x && a.representative == b.representative);
  // The compact tail must preserve source IDs, quadric history, corner
  // list order, normals and closed-edge adjacency after non-contiguous drops.
  a.rebuildTail();
  assert(a.f.size() == b.count && a.order.size() == b.count);
  assert(a.tree.size() == 2 * ((b.count + 7) / 8) - 1);
  assert(is_sorted(a.faceSource.begin(), a.faceSource.end()));
  assert(is_sorted(a.vertexSource.begin(), a.vertexSource.end()));
  for (Id v = 0; v < a.x.size(); ++v) {
    Id old = a.sourceVertex(v);
    assert(a.x[v] == b.x[old]);
    assert(a.q[v].cost({1, 2, 3}) == b.q[old].cost({1, 2, 3}));
    Id prev = b.head[old];
    for (Id c = a.head[v]; c != none; c = a.next[c]) {
      assert(prev == 3 * a.sourceFace(c / 3) + c % 3);
      assert(a.vertex(c) == v && a.reverseEdge(c) != none);
      prev = b.next[prev];
    }
    assert(prev == none);
  }
  for (Id i = 0; i < a.f.size(); ++i) {
    Id old = a.sourceFace(i);
    assert(a.normal[i] == b.normal[old]);
    auto &node = a.tree[a.leaf[i]];
    for (Id j = 0; j < 3; ++j) {
      Id v = a.f[i][j];
      assert(a.sourceVertex(v) == b.f[old][j]);
      for (int k = 0; k < 3; ++k)
        assert(node.box.lo[k] <= a.x[v][k] && a.x[v][k] <= node.box.hi[k]);
    }
  }
}
