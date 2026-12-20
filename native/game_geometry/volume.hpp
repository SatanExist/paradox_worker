#pragma once
#include "core.hpp"

namespace core {
// Projection changes positions only, so the component partition is fixed.
class VolumeGuard {
  vector<Id> owner;
  vector<SignedVolume> totals;

public:
  explicit VolumeGuard(const Mesh &s) : owner(s.x.size(), none) {
    vector<Id> stack;
    for (Id seed = 0; seed < s.x.size(); ++seed) {
      if (owner[seed] != none)
        continue;
      Id id = Id(totals.size());
      totals.emplace_back();
      owner[seed] = id;
      stack.push_back(seed);
      while (!stack.empty()) {
        Id v = stack.back();
        stack.pop_back();
        for (Id c = s.head[v]; c != none; c = s.next[c]) {
          if (s.reverseEdge(c) == none)
            throw logic_error("open projection input");
          Id w = s.vertex(c, 1);
          if (owner[w] == none) {
            owner[w] = id;
            stack.push_back(w);
          }
          if (c % 3 == 0)
            totals.back().face(s.x[v], s.x[w], s.x[s.vertex(c, 2)], 1);
        }
      }
      if (!totals.back().positive())
        throw logic_error("nonpositive projection input");
    }
  }

  // Call last, immediately before committing a single vertex move.
  bool accept(const Mesh &s, Id v, XYZ p) {
    auto &current = totals[owner[v]];
    SignedVolume trial = current;
    for (Id c = s.head[v]; c != none; c = s.next[c]) {
      XYZ b = s.x[s.vertex(c, 1)], d = s.x[s.vertex(c, 2)];
      trial.face(s.x[v], b, d, -1);
      trial.face(p, b, d, 1);
    }
    if (!trial.positive())
      return false;
    current = std::move(trial);
    return true;
  }
};
} // namespace core
