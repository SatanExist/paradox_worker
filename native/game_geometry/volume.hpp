#pragma once
#include "core.hpp"

namespace core {
// Six times the oriented volume. Non-overlapping double expansion, low
// terms first. Binary32 triple products fit the binary64 exponent range.
// Requires precise floating point (no reassociation).
struct SignedVolume {
  vector<double> terms;

  void add(double x) {
    size_t n = 0;
    for (double y : terms) {
      // TwoSum retains the roundoff of each addition.
      double s = x + y, z = s - x;
      double residual = (x - (s - z)) + (y - z);
      if (residual != 0)
        terms[n++] = residual;
      x = s;
    }
    terms.resize(n);
    if (x != 0)
      terms.push_back(x);
  }

  void product(double a, double b, double c) {
    double ab = a * b; // exact for two binary32 inputs
    double high = ab * c;
    add(std::fma(ab, c, -high));
    add(high);
  }

  void face(XYZ a, XYZ b, XYZ c, int sign) {
    for (int i = 0; i < 3; i++) {
      int j = (i + 1) % 3, k = (i + 2) % 3;
      product(sign * a[i], b[j], c[k]);
      product(-sign * a[i], b[k], c[j]);
    }
  }

  bool positive() const { return !terms.empty() && terms.back() > 0; }
};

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
