#include "../core.hpp"
#include <cassert>
using namespace core;

// Two perpendicular sheets share copies of their center line.
constexpr Id side = 13, sheet = side * side;
void sheets(Mesh &s, Id n, float center, float step) {
  for (int plane : {0, 1}) {
    Id base = Id(s.x.size());
    for (Id i = 0; i < n; ++i)
      for (Id j = 0; j < n; ++j) {
        float a = center + (int(i) - int(n / 2)) * step;
        float b = (int(j) - int(n / 2)) * step;
        s.x.push_back(plane ? XYZ{a, 0, b} : XYZ{a, b, 0});
        s.locked.push_back(!b ? Mesh::seam : 0);
        if (i + 1 < n && j + 1 < n) {
          Id k = base + i * n + j;
          s.f.push_back({k, k + n, k + 1});
          s.f.push_back({k + 1, k + n, k + n + 1});
        }
      }
  }
}

void noHits(const Mesh &s) {
  for (Id i = 0; i < s.f.size(); ++i)
    if (s.f[i][0] != none)
      for (Id j = 0; j < i; ++j)
        if (s.f[j][0] != none)
          assert(!s.intersects(s.f[i], s.tri(s.f[i]), s.f[j], s.tri(s.f[j])));
}

// Reverse the ID order of just the central copies of the second short
// seam. The first target copy is then paired with the second source.
void multipleSeams() {
  Mesh input;
  sheets(input, side, 0, .125f);
  for (float center : {-1.25f, 1.25f})
    sheets(input, 3, center, .25f);
  constexpr Id first = 2 * sheet, second = first + 18;
  for (Face &h : input.f)
    for (Id &v : h)
      if (v == second + 4 || v == second + 13)
        v = v == second + 4 ? second + 13 : second + 4;
  noHits(input);
  Mesh s = input;
  s.run(400, 4);
  assert(s.bulkAccepted && s.seamAccepted >= 2 && s.count <= 400);
  assert(s.vertexSource.front() < first && s.vertexSource.size() < input.x.size());
  auto rep = [&](Id v) {
    for (Id steps = 0; s.representative.at(v) != v; ++steps) {
      assert(steps < input.x.size());
      v = s.representative.at(v);
    }
    return v;
  };
  for (Id base : {first, second}) {
    Id a = rep(base + (base == first ? 4 : 13));
    Id b = rep(base + (base == first ? 13 : 4));
    assert((a == base + 1 || a == base + 7) && b == a + 9);
    assert(input.x[a] == input.x[b]);
  }
  for (Id i = 0; i < s.f.size(); ++i)
    if (s.f[i][0] != none)
      for (Id j = 0; j < 3; ++j)
        assert(rep(input.f.at(s.sourceFace(i))[j]) == s.sourceVertex(s.f[i][j]));
  noHits(s);
}

int main() {
  multipleSeams();
  Mesh input;
  sheets(input, side, 0, .125f);
  input.locked[3 * side + 3] = 1; // ordinary interior lock
  // Known paired contraction from run44 smoke, with IDs shifted by compaction.
  sheets(input, 3, 1.25f, .25f);
  constexpr Id budget = 400;
  Mesh s = input;
  s.init(budget, true);
  auto mask = s.frozenRing();
  assert(mask.size() == s.x.size());
  assert(mask[3 * side + 3] && mask[3 * side + 4] && !mask[8 * side + 3]);
  noHits(s);
  s.simplifyBatches((s.count + budget) / 2, 4, mask);
  assert(s.bulkAccepted && s.owner.empty());
  for (Id i = 0; i < s.x.size(); ++i)
    if (mask[i])
      assert(s.x[i] == input.x[i] && s.representative[i] == i);
  for (Id i = 0; i < input.f.size(); ++i)
    for (Id v : input.f[i])
      if (s.locked[v] || s.boundary[v])
        assert(s.f[i] == input.f[i]);
  noHits(s);
  auto boundary = s.boundary, locks = s.locked;
  s.rebuildTail();
  for (Id v = 0; v < s.x.size(); ++v) {
    Id old = s.sourceVertex(v);
    assert(s.locked[v] == locks[old]);
    assert(s.boundary[v] == boundary[old]);
  }
  Mesh result = input;
  result.run(budget, 4);
  assert(result.bulkAccepted == s.bulkAccepted && result.tailStart == s.count);
  assert(result.seamAccepted > 0 && result.count <= budget);
  auto rep = [&](Id v) {
    while (result.representative[v] != v)
      v = result.representative[v];
    return v;
  };
  constexpr Id mid = 2 * sheet + 4;
  assert(rep(mid) != mid && rep(mid + 9) != mid + 9);
  assert(rep(mid) != rep(mid + 9) && input.x[rep(mid)] == input.x[rep(mid + 9)]);
  for (Id v = side / 2; v < sheet; v += side) {
    Id a = rep(v), b = rep(v + sheet);
    assert(a != b && input.x[a] == input.x[b]);
  }
  for (Id i = 0; i < result.f.size(); ++i)
    if (result.f[i][0] != none)
      for (Id j = 0; j < 3; ++j)
        assert(rep(input.f[result.sourceFace(i)][j]) ==
               result.sourceVertex(result.f[i][j]));
  noHits(result);
}
