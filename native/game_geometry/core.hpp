#pragma once
#include "spatial.hpp"
#include "pool.hpp"
#include <atomic>
#include <barrier>
#include <functional>
#include <thread>
#include <cfloat>
#include <chrono>
#include <cstdint>
#include <limits>
#include <cmath>
#include <numeric>
#include <map>
#include <set>
#include <stdexcept>
#include <unordered_map>
namespace core {
using namespace spatial;
using namespace std;
using P = Point;
using XYZ = array<float, 3>;
constexpr Id none = ~0u;
inline P operator+(P a, P b) { return {a.x + b.x, a.y + b.y, a.z + b.z}; }
inline P operator*(P a, double s) { return {a.x * s, a.y * s, a.z * s}; }
inline double sq(P a) { return dot(a, a); }
inline P point(XYZ x) { return {x[0], x[1], x[2]}; }
inline XYZ pack(P a) { return {float(a.x), float(a.y), float(a.z)}; }
struct Quad {
  double a = 0, b = 0, c = 0, d = 0, e = 0, f = 0, g = 0, h = 0, i = 0, j = 0;
  void add(P n, P p, double w) {
    double t = -dot(p, n), x = n.x * w, y = n.y * w, z = n.z * w;
    a += x * n.x;
    b += x * n.y;
    c += x * n.z;
    d += x * t;
    e += y * n.y;
    f += y * n.z;
    g += y * t;
    h += z * n.z;
    i += z * t;
    j += t * t * w;
  }
  Quad operator+(const Quad &q) const {
    return {a + q.a, b + q.b, c + q.c, d + q.d, e + q.e,
            f + q.f, g + q.g, h + q.h, i + q.i, j + q.j};
  }
  P mul(P p) const {
    return {a * p.x + b * p.y + c * p.z, b * p.x + e * p.y + f * p.z,
            c * p.x + f * p.y + h * p.z};
  }
  P lin() const { return {d, g, i}; }
  double cost(P p) const { return max(0., dot(p, mul(p) + lin() * 2) + j); }
  bool solve(P &p) const {
    P x{a, b, c}, y{b, e, f}, z{c, f, h};
    P r = cross(y, z);
    double det = dot(x, r), s = a + e + h;
    if (det <= sqrt(DBL_EPSILON) * s * s * s)
      return false;
    p = (r * d + cross(z, x) * g + cross(x, y) * i) * (-1 / det);
    return true;
  }
};
struct Choice {
  double cost;
  XYZ pos;
};
struct Options {
  Choice v[4];
  int n = 0;
  void add(const Quad &q, P p) {
    XYZ x = pack(p);
    for (int k = 0; k < n; k++)
      if (v[k].pos == x)
        return;
    double w = q.cost(point(x));
    int k = n++;
    while (k && v[k - 1].cost > w) {
      v[k] = v[k - 1];
      --k;
    }
    v[k] = {w, x};
  }
};
// With a common vertex, any extra intersection reaches at least one opposite
// edge. For a shared edge only coplanar faces on the same side can overlap.
inline bool conflict(Face a, Triangle t, Face b, Triangle u) {
  int shared = 0, k = 0, l = 0;
  for (int i = 0; i < 3; i++)
    for (int j = 0; j < 3; j++)
      if (a[i] == b[j]) {
        shared++;
        k = i;
        l = j;
      }
  if (!shared)
    return overlaps(t, u);
  if (shared == 3)
    return true;
  if (shared == 2) {
    P n = t.normal(), m = u.normal();
    // Split fans need not traverse their shared geometric edge in
    // opposite directions. Compare both normals in the same edge frame.
    bool sameDirection =
        a[(k + 1) % 3] == b[(l + 1) % 3] || a[(k + 2) % 3] == b[(l + 2) % 3];
    if (!sameDirection)
      m = m * (-1);
    return dot(n, m) >= 0 && sq(cross(n, m)) <= DBL_EPSILON * sq(n) * sq(m);
  }
  // With exactly one shared vertex, two incident edges on the same
  // ray overlap. Test directly before SAT: projecting onto a derived
  // axis can round an exact endpoint contact into a separating gap.
  for (int i : {1, 2}) {
    P v = t.p[(k + i) % 3] - t.p[k];
    for (int j : {1, 2}) {
      P w = u.p[(l + j) % 3] - u.p[l];
      if (dot(v, w) > 0 && sq(cross(v, w)) == 0)
        return true;
    }
  }
  auto segment = [](Triangle r, int i) {
    r.p[i] = r.p[(i + 1) % 3];
    return r;
  };
  return overlaps(t, segment(u, l)) || overlaps(u, segment(t, k));
}
struct Box {
  XYZ lo{FLT_MAX, FLT_MAX, FLT_MAX}, hi{-FLT_MAX, -FLT_MAX, -FLT_MAX};
  void add(XYZ p) {
    for (int i = 0; i < 3; i++) {
      lo[i] = min(lo[i], p[i]);
      hi[i] = max(hi[i], p[i]);
    }
  }
  void merge(const Box &b) {
    if (b.lo[0] <= b.hi[0]) {
      add(b.lo);
      add(b.hi);
    }
  }
  bool meets(const Box &b) const {
    for (int i = 0; i < 3; i++)
      if (lo[i] > b.hi[i] || hi[i] < b.lo[i])
        return false;
    return true;
  }
};
struct Node {
  Box box;
  Id first, count;
};
// Preorder tree. A left subtree of L leaves occupies 2L-1 slots.
struct Key {
  double cost;
  Id corner;
  bool operator<(const Key &b) const {
    return cost < b.cost || (cost == b.cost && corner < b.corner);
  }
};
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

struct Edit {
  Id id;
  Face ids;
  Triangle t;
  Box box;
  bool changed;
  P plane;
  double extent;

  void preparePlane() {
    plane = t.normal();
    P d = point(box.hi) - point(box.lo);
    extent = max({d.x, d.y, d.z});
  }

  // Use only axes tested by overlaps(t, opposite edge). Keep its
  // origin/order and require a gap larger than the projection roundoff.
  static bool excludes(const Triangle &face, P n, int apex, P p, P q,
                       double scale) {
    P a = face.p[1] - face.p[0], b = face.p[2] - face.p[0];
    p = p - face.p[0];
    q = q - face.p[0];
    auto gap = [&](P axis) {
      double e = (32 * DBL_EPSILON) * scale *
                 (abs(axis.x) + abs(axis.y) + abs(axis.z));
      double i = dot(axis, a), j = dot(axis, b);
      double x = dot(axis, p), y = dot(axis, q);
      return max({0., i, j}) + e < min(x, y) || min({0., i, j}) - e > max(x, y);
    };
    return gap(n) || gap(cross(n, face.edge(apex))) ||
           gap(cross(n, face.edge((apex + 2) % 3)));
  }
};
// One validation context per simultaneous trial. Mesh owns the serial one.
struct Trial {
  vector<Id> star, neighbors, common;
  vector<Edit> edits;
  SignedVolume volumeChange;
  Id blocker = none;
  long long linkReject = 0, turnReject = 0, hitReject = 0, queries = 0, tests = 0;
};
// The calling thread participates. A completed pass is a publication barrier
// for the next one. Chunk size changes scheduling only, never priority.
class Team {
  bool serial = false;
  barrier<> sync;
  atomic<Id> cursor;
  Id end = 0, grain = 0;
  function<void(Id, Id)> task;
  vector<jthread> threads;
  vector<exception_ptr> errors;
  void work(Id id) {
    try {
      for (;;) {
        Id begin = cursor.fetch_add(grain, memory_order_relaxed);
        if (begin >= end)
          break;
        task(begin, min(end, begin + grain));
      }
    } catch (...) {
      errors[id] = current_exception();
    }
  }
public:
  explicit Team(Id n) : sync(n), errors(n) {
    try {
      for (Id i = 1; i < n; ++i)
        threads.emplace_back([this, i] {
          for (;;) {
            sync.arrive_and_wait();
            if (!task)
              return;
            work(i);
            sync.arrive_and_wait();
          }
        });
    } catch (...) {
      for (size_t i = threads.size() + 1; i < n; ++i)
        sync.arrive_and_drop();
      sync.arrive_and_wait();
      throw;
    }
  }
  ~Team() {
    task = {};
    sync.arrive_and_wait();
  }
  // Use the fan count even for the refit, whose work units are BVH ranges.
  static constexpr Id serialLimit = 32;
  void candidates(Id count) { serial = count <= serialLimit; }
  template<class F> void run(Id n, Id chunk, F fn) {
    if (serial || n <= chunk || threads.empty()) {
      if (n)
        fn(0, n);
      return;
    }
    end = n;
    grain = chunk;
    task = fn;
    cursor.store(0, memory_order_relaxed);
    sync.arrive_and_wait();
    work(0);
    sync.arrive_and_wait();
    for (auto &e : errors)
      if (e)
        rethrow_exception(e);
  }
};

struct Proposal : Trial {
  Key key;
  double nextCost;
  int position;
  Id a, b;
  XYZ point;
  Box box;
  bool ok;
  void bound() {
    box = {};
    for (auto &e : edits)
      if (e.changed)
        box.merge(e.box);
  }
};

// Independent stars have distinct vertex IDs, but can collide in space.
// This temporary index covers NEW positions, including motion outside the
// old BVH. A lower-priority proposal yields even if its blocker also yields.
struct Conflicts {
  const vector<Proposal> &items;
  vector<Id> ids;
  vector<Node> index;
  explicit Conflicts(const vector<Proposal> &p, Id n) : items(p) {
    for (Id i = 0; i < n; ++i)
      if (p[i].ok && p[i].box.lo[0] <= p[i].box.hi[0])
        ids.push_back(i);
    if (!ids.empty()) {
      index.resize(2 * ((ids.size() + 7) / 8) - 1);
      build(0, 0, Id(ids.size()));
    }
  }
  void build(Id i, Id begin, Id end) {
    auto &node = index[i];
    for (Id j = begin; j < end; j++)
      node.box.merge(items[ids[j]].box);
    if (end - begin <= 8) {
      node.first = begin;
      node.count = end - begin;
      return;
    }
    P span = point(node.box.hi) - point(node.box.lo);
    int k = span.y > span.x;
    if (span.z > span.axis(k))
      k = 2;
    Id left = ((end - begin + 7) / 8) / 2, mid = begin + 8 * left;
    auto centre = [&](Id j) {
      auto &b = items[j].box;
      return b.lo[k] + b.hi[k];
    };
    nth_element(ids.begin() + begin, ids.begin() + mid, ids.begin() + end,
                [&](Id a, Id b) { return centre(a) < centre(b); });
    node.first = i + 2 * left;
    node.count = 0;
    build(i + 1, begin, mid);
    build(node.first, mid, end);
  }
  bool blocked(const Proposal &p, Id i = 0) const {
    if (index.empty() || !p.box.meets(index[i].box))
      return false;
    auto &node = index[i];
    if (!node.count)
      return blocked(p, i + 1) || blocked(p, node.first);
    for (Id j = node.first; j < node.first + node.count; ++j) {
      auto &other = items[ids[j]];
      if (!(other.key < p.key) || !p.box.meets(other.box))
        continue;
      for (auto &r : p.edits)
        if (r.changed && r.box.meets(other.box))
          for (auto &s : other.edits)
            if (s.changed && r.box.meets(s.box) &&
                conflict(r.ids, r.t, s.ids, s.t))
              return true;
    }
    return false;
  }
};
struct Mesh : Trial {
  long long degreeReject = 0, seamCandidates = 0, seamAccepted = 0;
  // Only copies of the same prepared source vertex may share this tag
  // at equal XYZ. Ordinary corner locks never grant geometric adjacency.
  static constexpr unsigned char seam = 2;
  using Edge = pair<Id, Id>;
  using Degrees = map<Edge, int>;
  // Only an edge incident to a split vertex can be overloaded by
  // welding. Count all incident faces across copies, not just this fan.
  map<Id, Id> owner;
  Degrees degrees, delta;
  bool batch = false;
  Id group(Id a) const { return locked[a] == seam ? owner.at(a) : a; }
  void addFace(Degrees &d, Face h, int amount) const {
    for (int i = 0; i < 3; i++) {
      Id a = h[i], b = h[(i + 1) % 3];
      if (locked[a] == seam || locked[b] == seam)
        d[minmax(group(a), group(b))] += amount;
    }
  }
  bool degreeOK() {
    delta.clear();
    if (owner.empty())
      return true;
    for (Id i : star)
      addFace(delta, f[i], -1);
    for (auto &r : edits)
      addFace(delta, r.ids, 1);
    int growth = 0;
    for (auto &[edge, d] : delta)
      if (d) {
        auto it = degrees.find(edge);
        int before = it == degrees.end() ? 0 : it->second;
        if (!batch && d > 0 && before + d > 2)
          return false;
        growth += int(before + d > 2) - int(before > 2);
      }
    return growth <= 0;
  }
  void updateDegree() {
    for (auto &[edge, d] : delta)
      if (d)
        if (!(degrees[edge] += d))
          degrees.erase(edge);
  }
  // A collapse preserves component membership. Keep the labels in the
  // original index space across tail compaction, before welding seam copies.
  vector<Id> component;
  vector<SignedVolume> volumes;
  map<Id, SignedVolume> seamVolumes;
  void initVolumes() {
    component.assign(x.size(), none);
    vector<Id> stack;
    constexpr Id open = none - 1;
    for (Id seed = 0; seed < x.size(); ++seed) {
      if (component[seed] != none || head[seed] == none) continue;
      Id id = Id(volumes.size());
      bool closed = true;
      component[seed] = id;
      stack.assign(1, seed);
      for (size_t j = 0; j < stack.size(); ++j) {
        Id a = stack[j];
        closed &= !boundary[a];
        for (Id c = head[a]; c != none; c = next[c]) {
          Id b = vertex(c, 1);
          if (component[b] == none) {
            component[b] = id;
            stack.push_back(b);
          }
        }
      }
      if (closed) volumes.emplace_back();
      else for (Id a : stack) component[a] = open;
    }
    for (Id &id : component)
      if (id == open) id = none;
    for (Face h : f) {
      Id id = component[h[0]];
      if (id != none) volumes[id].face(x[h[0]], x[h[1]], x[h[2]], 1);
    }
  }
  Id shell(Id v) const { return component[sourceVertex(v)]; }
  static bool sameSign(const SignedVolume &a, const SignedVolume &b) {
    return !a.terms.empty() && !b.terms.empty() && a.positive() == b.positive();
  }
  // Old star includes the disappearing faces. The edited triangles already
  // contain the rounded binary32 positions that replaceFan will store.
  template<class Target> void volumeDelta(const Trial &w, Target target) const {
    for (Id i : w.star) {
      Face h = f[i];
      if (auto *s = target(h[0])) s->face(x[h[0]], x[h[1]], x[h[2]], -1);
    }
    for (auto &r : w.edits)
      if (auto *s = target(r.ids[0]))
        s->face(pack(r.t.p[0]), pack(r.t.p[1]), pack(r.t.p[2]), 1);
  }
  bool reserveVolume(Id a, const Trial &w) {
    Id id = shell(a);
    if (id == none) return true;
    auto &sum = volumes[id];
    auto candidate = sum;
    for (double d : w.volumeChange.terms) candidate.add(d);
    if (!sameSign(sum, candidate)) return false;
    sum = std::move(candidate);
    return true;
  }
  // Synchronized seam moves can affect multiple closed components.
  bool reserveSeamVolumes() {
    seamVolumes.clear();
    volumeDelta(*this, [&](Id v) -> SignedVolume * {
      Id id = shell(v);
      return id == none ? nullptr : &seamVolumes.try_emplace(id, volumes[id]).first->second;
    });
    for (auto &[id, sum] : seamVolumes)
      if (!sameSign(volumes[id], sum)) return false;
    for (auto &[id, sum] : seamVolumes) volumes[id] = std::move(sum);
    return true;
  }
  vector<Edge> partners;
  // One bijection across all copies, no junctions, no independent
  // movement of seam vertices. All faces are tested before any write.
  bool trySeam(const vector<Id> &from, const vector<Id> &to) {
    if (from.size() != to.size())
      return false;
    partners.clear();
    vector<Id> all;
    vector<Edit> trial;
    for (Id b : from) {
      Id a = none;
      for (Id c = head[b]; c != none; c = next[c])
        for (int j : {1, 2}) {
          Id v = vertex(c, j);
          if (find(to.begin(), to.end(), v) == to.end())
            continue;
          if (a != none && a != v)
            return false;
          a = v;
        }
      if (a == none || !link(a, b))
        return false;
      for (auto pair : partners)
        if (pair.first == a)
          return false;
      partners.emplace_back(a, b);
      all.insert(all.end(), star.begin(), star.end());
      trial.insert(trial.end(), edits.begin(), edits.end());
    }
    sort(all.begin(), all.end());
    if (adjacent_find(all.begin(), all.end()) != all.end())
      return false;
    star.swap(all);
    edits.swap(trial);
    if (!degreeOK())
      return false;
    Id a = to.front(), b = from.front();
    if (!valid(a, b, x[a]))
      return false;
    for (auto [keep, drop] : partners)
      if (drop != b) {
        q[keep] = q[keep] + q[drop];
        representative[sourceVertex(drop)] = sourceVertex(keep);
      }
    // The first pair may be permuted with respect to the group order.
    apply(partners[0].first, b, x[a]);
    return true;
  }
  void prepareSeams(Id budget) {
    map<XYZ, Id> first;
    map<Id, vector<Id>> groups;
    for (Id i = 0; i < x.size(); i++)
      if (locked[i] == seam) {
        Id id = first.emplace(x[i], i).first->second;
        owner[i] = id;
        groups[id].push_back(i);
      }
    if (groups.empty())
      return;
    for (Face h : f)
      addFace(degrees, h, 1);
    if (count <= budget)
      return;
    map<Id, vector<Id>> line;
    for (auto &[edge, m] : degrees)
      if (m > 2) {
        auto [a, b] = edge;
        line[a].push_back(b);
        line[b].push_back(a);
      }
    set<Id> used;
    batch = true;
    for (auto &[b, copies] : groups) {
      if (count <= budget)
        break;
      auto &arms = line[b];
      if (arms.size() != 2 || used.contains(b) || used.contains(arms[0]) ||
          used.contains(arms[1]))
        continue;
      P u = pos(arms[0]) - pos(b), v = pos(b) - pos(arms[1]);
      // Same corner threshold as for the open boundary.
      if (dot(u, v) <= sqrt(.5 * sq(u) * sq(v)))
        continue;
      if (sq(u) > sq(v))
        swap(arms[0], arms[1]);
      for (Id a : arms)
        if (groups.contains(a)) {
          ++seamCandidates;
          if (trySeam(copies, groups.at(a))) {
            ++seamAccepted;
            used.insert(b);
            used.insert(arms.begin(), arms.end());
            break;
          }
        }
    }
    batch = false;
  }
  bool intersects(Face a, Triangle t, Face b, Triangle u) const {
    for (Id &v : b)
      if (locked[v] == seam)
        for (Id w : a)
          if (locked[w] == seam && x[v] == x[w]) {
            v = w;
            break;
          }
    return conflict(a, t, b, u);
  }
  // Both boxes have already passed the inclusive intersection test.
  // Only cull a certified strict separation. A shared point alone is
  // legal; coplanar edges, split seams and uncertain signs use conflict.
  bool contact(const Edit &r, Face h, const Triangle &u) const {
    bool m0 = has(r.ids, h[0]), m1 = has(r.ids, h[1]), m2 = has(r.ids, h[2]);
    int shared = int(m0) + int(m1) + int(m2);
    if (shared >= 2) {
      // Same non-coplanarity condition as conflict, independent of winding.
      P n = u.normal();
      if (shared == 2 &&
          sq(cross(r.plane, n)) > DBL_EPSILON * sq(r.plane) * sq(n))
        return false;
      return intersects(r.ids, r.t, h, u);
    }
    P o = r.t.p[0], a = u.p[0] - o, b = u.p[1] - o, c = u.p[2] - o;
    double scale = max({abs(a.x), abs(a.y), abs(a.z), abs(b.x), abs(b.y),
                        abs(b.z), abs(c.x), abs(c.y), abs(c.z)});
    if (!shared) {
      // Six terms in orient3d, with rounded differences and products.
      double bound =
          (64 * DBL_EPSILON) * r.extent * r.extent * max(scale, r.extent);
      double da = dot(r.plane, a), db = dot(r.plane, b), dc = dot(r.plane, c);
      if (min({da, db, dc}) > bound || max({da, db, dc}) < -bound)
        return false;
    } else {
      int i = m0 ? 0 : (m1 ? 1 : 2);
      int k = r.ids[0] == h[i] ? 0 : (r.ids[1] == h[i] ? 1 : 2);
      // One-sided separation alone need not reproduce the conservative
      // coplanar result of the two opposite-edge tests.
      double span = 2 * max(scale, r.extent);
      if (Edit::excludes(r.t, r.plane, k, u.p[(i + 1) % 3], u.p[(i + 2) % 3],
                         span) &&
          Edit::excludes(u, u.normal(), i, r.t.p[(k + 1) % 3],
                         r.t.p[(k + 2) % 3], span))
        return false;
    }
    return intersects(r.ids, r.t, h, u);
  }
  // A local failure lasts for one pair of endpoint stars. An external
  // contact also depends on the exact triangle that blocked the proposal.
  struct Blocker {
    int rank;
    Id face;
    Face ids;
    array<XYZ, 3> points;
  };
  struct Rejection {
    Id version;
    bool topology = false;
    unsigned local = 0;
    vector<Blocker> external;
  };
  unordered_map<Id, Rejection> rejected;
  vector<Id> changed;
  Id clock = 0;
  long long skipped = 0, skippedLink = 0;
  array<XYZ, 3> coords(Face h) const { return {x[h[0]], x[h[1]], x[h[2]]}; }
  unsigned cached(Id c, Id version, bool &topology) {
    auto it = rejected.find(c);
    if (it == rejected.end())
      return 0;
    auto &r = it->second;
    if (r.version != version) {
      rejected.erase(it);
      return 0;
    }
    topology = r.topology;
    unsigned mask = r.local;
    erase_if(r.external, [&](const Blocker &b) {
      return f[b.face] != b.ids || coords(b.ids) != b.points;
    });
    for (auto &b : r.external)
      mask |= 1u << b.rank;
    return mask;
  }
  vector<XYZ> x, normal;
  vector<Face> f;
  vector<Quad> q;
  vector<Id> head, next, order, leaf, parent, slot, representative;
  vector<unsigned char> boundary, locked;
  vector<Node> tree;
  vector<Key> heap;
  Id count = 0;
  long long accepted[4]{};
  bool audit = false;
  P pos(Id i) const { return point(x[i]); }
  Triangle tri(Face a) const { return {pos(a[0]), pos(a[1]), pos(a[2])}; }
  Id vertex(Id c, int offset = 0) const {
    return f[c / 3][(c % 3 + offset) % 3];
  }
  void attach(Id c) {
    auto &h = head[vertex(c)];
    next[c] = h;
    h = c;
  }
  void detach(Id c) {
    Id *h = &head[vertex(c)];
    while (*h != c)
      h = &next[*h];
    *h = next[c];
  }
  Id reverseEdge(Id c) const {
    Id a = vertex(c);
    for (Id j = head[vertex(c, 1)]; j != none; j = next[j])
      if (vertex(j, 1) == a)
        return j;
    return none;
  }
  void refit(Id i) {
    auto &n = tree[i];
    n.box = {};
    if (n.count) {
      for (Id j = n.first; j < n.first + n.count; j++) {
        auto a = f[order[j]];
        if (a[0] != none)
          for (Id v : a)
            n.box.add(x[v]);
      }
    } else {
      n.box.merge(tree[i + 1].box);
      n.box.merge(tree[n.first].box);
    }
  }
  void refitPath(Id face) {
    for (Id i = leaf[face]; i != none; i = parent[i]) {
      Box old = tree[i].box;
      refit(i);
      if (tree[i].box.lo == old.lo && tree[i].box.hi == old.hi)
        break;
    }
  }
  void build(Id i, Id start, Id end, Id up) {
    parent[i] = up;
    if (end - start <= 8) {
      tree[i] = {Box{}, start, end - start};
      for (Id j = start; j < end; j++)
        leaf[order[j]] = i;
      refit(i);
      return;
    }
    Box box;
    for (Id j = start; j < end; j++)
      for (Id v : f[order[j]])
        box.add(x[v]);
    P span = point(box.hi) - point(box.lo);
    int k = span.y > span.x;
    if (span.z > span.axis(k))
      k = 2;
    Id leftLeaves = ((end - start + 7) / 8) / 2, mid = start + 8 * leftLeaves,
       right = i + 2 * leftLeaves;
    auto centre = [&](Id j) {
      auto a = f[j];
      return x[a[0]][k] + x[a[1]][k] + x[a[2]][k];
    };
    nth_element(order.begin() + start, order.begin() + mid, order.begin() + end,
                [&](Id a, Id b) { return centre(a) < centre(b); });
    tree[i].first = right;
    build(i + 1, start, mid, i);
    build(right, mid, end, i);
    refit(i);
  }
  Options options(Id a, Id b) const {
    Quad m = q[a] + q[b];
    Options o;
    P s = pos(a), t = pos(b), v = t - s, p;
    if (locked[a] || locked[b] || boundary[a] != boundary[b]) {
      o.add(m, locked[a] || (!locked[b] && boundary[a]) ? s : t);
      return o;
    }
    if (!boundary[a] && m.solve(p))
      o.add(m, p);
    double r = dot(v, m.mul(v));
    double u = r > DBL_EPSILON * sq(v) * (m.a + m.e + m.h)
                   ? clamp(-dot(v, m.mul(s) + m.lin()) / r, 0., 1.)
                   : .5;
    o.add(m, s + v * u);
    o.add(m, s);
    o.add(m, t);
    return o;
  }
  void put(Id i, Key k) {
    heap[i] = k;
    slot[k.corner] = i;
  }
  void fix(Id i, Key k) {
    while (i && k < heap[(i - 1) / 2]) {
      put(i, heap[(i - 1) / 2]);
      i = (i - 1) / 2;
    }
    while (i * 2 + 1 < heap.size()) {
      Id j = i * 2 + 1;
      if (j + 1 < heap.size() && heap[j + 1] < heap[j])
        j++;
      if (!(heap[j] < k))
        break;
      put(i, heap[j]);
      i = j;
    }
    put(i, k);
  }
  void erase(Id c) {
    Id i = slot[c];
    if (i == none)
      return;
    slot[c] = none;
    Key k = heap.back();
    heap.pop_back();
    if (i < heap.size())
      fix(i, k);
  }
  void push(Key k) {
    heap.emplace_back();
    fix(Id(heap.size() - 1), k);
  }
  void schedule(Id c) {
    Id a = vertex(c), b = vertex(c, 1);
    if (a > b) {
      if (!boundary[a] || !boundary[b] || reverseEdge(c) != none)
        return;
    }
    if (slot[c] == none && !(locked[a] && locked[b]))
      push({options(a, b).v[0].cost, c});
  }
  void fillQueue() {
    for (Id i = 0; i < f.size(); i++)
      if (f[i][0] != none)
        for (Id j = 3 * i; j < 3 * i + 3; j++)
          schedule(j);
  }
  void indexFaces() {
    order.resize(count);
    iota(order.begin(), order.end(), 0);
    leaf.resize(count);
    // Rebuilding can turn an old leaf into an internal node. Discard its
    // count and bounds together with the excess capacity of the old tree.
    tree = vector<Node>(2 * ((count + 7) / 8) - 1);
    parent.resize(tree.size());
    build(0, 0, count, none);
  }

  // Compact the BVH primitives in original ID order. Keep external IDs
  // for output provenance and preserve corner order and QEM tie-breaking.
  vector<Id> faceSource, vertexSource;
  Id sourceVertex(Id v) const {
    return vertexSource.empty() ? v : vertexSource[v];
  }
  Id sourceFace(Id i) const {
    return faceSource.empty() ? i : faceSource[i];
  }
  void rebuildTail() {
    // Seam ownership and degree tables are built after compaction.
    // Reuse the expired inverse leaf and version tables as old -> new maps.
    faceSource.reserve(count);
    for (Id i = 0; i < f.size(); ++i)
      if (f[i][0] != none) {
        leaf[i] = Id(faceSource.size());
        faceSource.push_back(i);
      }
    if (faceSource.size() != count)
      throw logic_error("inconsistent live face count");
    for (Id v = 0; v < head.size(); ++v)
      if (head[v] != none) {
        changed[v] = Id(vertexSource.size());
        vertexSource.push_back(v);
      }
    auto corner = [&](Id c) {
      return c == none ? none : 3 * leaf[c / 3] + c % 3;
    };
    // Source indices are increasing and never smaller than the destination.
    for (Id v = 0; v < vertexSource.size(); ++v) {
      Id old = vertexSource[v];
      x[v] = x[old];
      q[v] = q[old];
      locked[v] = locked[old];
      boundary[v] = boundary[old];
      head[v] = corner(head[old]);
    }
    for (Id i = 0; i < count; ++i) {
      Id old = faceSource[i];
      normal[i] = normal[old];
      for (Id j = 0; j < 3; ++j) {
        f[i][j] = changed[f[old][j]];
        next[3 * i + j] = corner(next[3 * old + j]);
      }
    }
    auto n = vertexSource.size();
    x.resize(n);
    q.resize(n);
    head.resize(n);
    locked.resize(n);
    boundary.resize(n);
    changed.assign(n, 0);
    f.resize(count);
    normal.resize(count);
    next.resize(3 * count);
    indexFaces();
  }
  void init(Id budget, bool deferQueue = false) {
    Id n = Id(x.size());
    count = Id(f.size());
    if (!n || !count || locked.size() != n || f.size() >= none / 3)
      throw invalid_argument("size");
    for (auto p : x)
      if (!isfinite(sq(point(p))) || sq(point(p)) > 4)
        throw invalid_argument("expected normalized coordinates");
    q.resize(n);
    normal.resize(count);
    boundary.resize(n);
    head.resize(n, none);
    next.resize(3 * count);
    if (!deferQueue)
      slot.resize(3 * count, none);
    representative.resize(n);
    iota(representative.begin(), representative.end(), 0);
    for (Id i = 0; i < count; i++) {
      for (Id a : f[i])
        if (a >= n)
          throw invalid_argument("index");
      Triangle t = tri(f[i]);
      P m = t.normal();
      double w = sqrt(sq(m));
      if (!w)
        throw invalid_argument("degenerate");
      m = m * (1 / w);
      normal[i] = pack(m);
      for (Id a : f[i])
        q[a].add(m, t.p[0], w);
      for (Id c = 3 * i; c < 3 * i + 3; c++)
        attach(c);
    }
    {
      vector<P> tangent(n);
      for (Id c = 0; c < 3 * count; c++)
        if (reverseEdge(c) == none) {
          Id a = vertex(c), b = vertex(c, 1);
          P d = pos(b) - pos(a);
          P m = cross(d, point(normal[c / 3]));
          m = m * (1 / sqrt(sq(m)));
          for (Id v : {a, b}) {
            boundary[v] = 1;
            q[v].add(m, pos(a), sqrt(sq(tri(f[c / 3]).normal())));
            P u = tangent[v];
            if (!locked[v] && sq(u) && dot(u, d) <= sqrt(.5 * sq(u) * sq(d)))
              locked[v] = 1;
            tangent[v] = d;
          }
        }
    }
    initVolumes();
    changed.resize(n);
    indexFaces();
    if (deferQueue)
      return;
    heap.reserve(3ull * count / 2 + n);
    prepareSeams(budget);
    fillQueue();
  }
  // Input is an oriented manifold after EXP-040 preflight. Compare both
  // vertices and edges of links. The latter excludes tetrahedron collapse.
  bool link(Id a, Id b) {
    return link(a, b, *this);
  }
  bool link(Id a, Id b, Trial &w) const {
    w.star.clear();
    w.neighbors.clear();
    w.common.clear();
    w.edits.clear();
    int removed = 0;
    for (Id c = head[a]; c != none; c = next[c]) {
      w.star.push_back(c / 3);
      for (int j : {1, 2})
        w.neighbors.push_back(vertex(c, j));
      if (has(f[c / 3], b))
        removed++;
    }
    if (removed != 1 && removed != 2)
      return false;
    if (removed == 2 && boundary[a] && boundary[b])
      return false;
    if (boundary[a] != boundary[b] &&
        (batch ? !boundary[a] : (boundary[a] ? locked[b] : locked[a])))
      return false;
    for (Id c = head[b]; c != none; c = next[c]) {
      if (!has(f[c / 3], a))
        w.star.push_back(c / 3);
      for (int j : {1, 2}) {
        Id v = vertex(c, j);
        if (find(w.neighbors.begin(), w.neighbors.end(), v) != w.neighbors.end() &&
            find(w.common.begin(), w.common.end(), v) == w.common.end())
          w.common.push_back(v);
      }
    }
    if (w.common.size() != removed || w.star.size() == removed)
      return false;
    for (Id i : w.star) {
      Face h = f[i];
      if (has(h, a) && has(h, b))
        continue;
      for (Id &v : h)
        if (v == b)
          v = a;
      for (auto &r : w.edits)
        if (has(r.ids, h[0]) && has(r.ids, h[1]) && has(r.ids, h[2]))
          return false;
      w.edits.push_back({i, h});
    }
    return true;
  }
  bool search(Id a, Id b, size_t limit) {
    return search(a, b, limit, *this);
  }
  bool search(Id a, Id b, size_t limit, Trial &w) const {
    Box ring;
    for (size_t j = 0; j < limit; ++j)
      if (w.edits[j].changed)
        ring.merge(w.edits[j].box);
    if (ring.lo[0] > ring.hi[0])
      return false;
    ++w.queries;
    // build() halves the leaf count at every level. With 32-bit face
    // indices and eight faces per leaf, 32 pending right children suffice.
    Id stack[32], top = 0;
    stack[top++] = 0;
    while (top) {
      Id i = stack[--top];
      const auto &n = tree[i];
      if (!n.box.meets(ring))
        continue;
      if (!n.count) {
        stack[top++] = n.first;
        stack[top++] = i + 1;
        continue;
      }
      for (Id j = n.first; j < n.first + n.count; j++) {
        Id id = order[j];
        Face h = f[id];
        if (h[0] == none || has(h, a) || has(h, b) ||
            (batch && binary_search(w.star.begin(), w.star.end(), id)))
          continue;
        w.tests++;
        Box box;
        for (Id v : h)
          box.add(x[v]);
        if (!ring.meets(box))
          continue;
        Triangle t = tri(h);
        for (size_t k = 0; k < limit; ++k) {
          const auto &r = w.edits[k];
          if (r.changed && r.box.meets(box) && contact(r, h, t)) {
            // Same blocker as face-major DFS: an earlier edit takes
            // priority over the first candidate for a later edit.
            w.blocker = id;
            limit = k;
            if (!limit)
              return true;
            break;
          }
        }
      }
    }
    return w.blocker != none;
  }
  bool valid(Id a, Id b, XYZ p) {
    if (!valid(a, b, p, *this)) return false;
    if (b == none) return true; // Projection has its own VolumeGuard.
    // Serial collapse callers commit immediately on success.
    return batch ? reserveSeamVolumes() : reserveVolume(a, *this);
  }
  bool valid(Id a, Id b, XYZ p, Trial &w) const {
    w.blocker = none;
    for (auto &r : w.edits) {
      r.changed = batch ? r.ids != f[r.id] : p != x[has(f[r.id], a) ? a : b];
      r.box = {};
      for (int j = 0; j < 3; j++) {
        XYZ y = r.ids[j] == a ? p : x[r.ids[j]];
        r.t.p[j] = point(y);
        r.box.add(y);
      }
      r.preparePlane();
      if (!r.changed)
        continue;
      P n = r.plane;
      if (dot(n, tri(f[r.id]).normal()) <= 0 ||
          dot(n, point(normal[r.id])) < .5 * sqrt(sq(n))) {
        w.turnReject++;
        return false;
      }
    }
    size_t limit = w.edits.size();
    for (size_t i = 0; i < limit; ++i) {
      const auto &r = w.edits[i];
      for (size_t j = 0; j < i; ++j) {
        const auto &s = w.edits[j];
        if ((r.changed || s.changed) && r.box.meets(s.box) &&
            contact(r, s.ids, s.t)) {
          limit = i;
          break;
        }
      }
    }
    if (search(a, b, limit, w) || limit < w.edits.size()) {
      ++w.hitReject;
      return false;
    }
    if (b != none && !batch && shell(a) != none) {
      w.volumeChange.terms.clear();
      volumeDelta(w, [&](Id) { return &w.volumeChange; });
    }
    return true;
  }
  void replaceFan(Id a, Id b, XYZ p, const Trial &w, bool parallel) {
    for (Id i : w.star)
      for (Id c = 3 * i; c < 3 * i + 3; c++) {
        if (!parallel)
          erase(c);
        detach(c);
      }
    for (Id i : w.star) {
      if (!parallel && has(f[i], a) && has(f[i], b))
        for (Id c = 3 * i; c < 3 * i + 3; c++)
          rejected.erase(c);
      f[i][0] = none;
    }
    x[a] = p;
    q[a] = q[a] + q[b];
    boundary[a] |= boundary[b];
    locked[a] |= locked[b];
    representative[sourceVertex(b)] = sourceVertex(a);
    for (auto &r : w.edits) {
      f[r.id] = r.ids;
      for (Id c = 3 * r.id; c < 3 * r.id + 3; c++)
        attach(c);
    }
  }
  void apply(Id a, Id b, XYZ p) {
    updateDegree();
    ++clock;
    // Every removed or reindexed face contains b. Faces incident only
    // to a change geometry precisely when the surviving point moves.
    for (Id i : star)
      if (has(f[i], b) || x[a] != p)
        for (Id v : f[i])
          changed[v] = clock;
    replaceFan(a, b, p, *this, false);
    count -= Id(star.size() - edits.size());
    for (Id i : star)
      refitPath(i);
    if (batch)
      return;
    for (auto &r : edits)
      for (Id c = 3 * r.id; c < 3 * r.id + 3; c++) {
        schedule(c);
        if (vertex(c) != a && vertex(c, 1) != a && vertex(c) > vertex(c, 1)) {
          Id other = reverseEdge(c);
          if (other != none) {
            erase(other);
            schedule(other);
          }
        }
      }
    if (audit)
      for (Id i = 0; i < f.size(); i++)
        if (f[i][0] != none)
          for (Id j = 0; j < i; j++)
            if (f[j][0] != none && intersects(f[i], tri(f[i]), f[j], tri(f[j])))
              throw logic_error("full scan");
  }
  static constexpr Id tail = 150000;
  Id rounds = 0, bulkAccepted = 0, crossReject = 0, tailStart = 0;
  double bulkMs = 0, initMs = 0, rebuildMs = 0;

  // Disjoint preorder intervals below a small serial tree. Each dirty leaf
  // is refitted once, then its ancestors in reverse preorder.
  struct RefitPlan {
    vector<Edge> ranges;
    vector<Id> top;
    vector<unsigned char> dirty;
    explicit RefitPlan(const Mesh &s) : dirty(s.tree.size()) {
      split(s, 0, Id(s.tree.size()));
    }
    void split(const Mesh &s, Id i, Id end) {
      // Split only for scheduling. Each task handles up to 1024 BVH nodes.
      if (end - i <= 1024) {
        ranges.emplace_back(i, end);
        return;
      }
      split(s, i + 1, s.tree[i].first);
      split(s, s.tree[i].first, end);
      top.push_back(i);
    }
    void update(Mesh &s, Team &team) {
      team.run(Id(ranges.size()), 1, [&](Id begin, Id end) {
        for (Id j = begin; j < end; j++) {
          auto [root, last] = ranges[j];
          for (Id i = last; i-- > root;)
            if (dirty[i]) {
              dirty[i] = 0;
              s.refit(i);
              if (i != root)
                dirty[s.parent[i]] = 1;
            }
        }
      });
      for (Id i : top)
        s.refit(i);
    }
  };

  template<class F> bool ring(Id a, Id b, F fn) const {
    // Eligible endpoints are interior, with one outgoing corner per neighbor.
    for (Id v : {a, b})
      for (Id c = head[v]; c != none; c = next[c])
        if (!fn(vertex(c, 1)))
          return false;
    return true;
  }
  // A binary exponent is an exact half-open cost interval [2^k, 2^(k+1)).
  // Zero gets a separate round. No absolute tolerance depends on mesh scale.
  static int band(double cost) {
    return cost == 0 ? numeric_limits<int>::min() : ilogb(cost);
  }
  // Freeze every vertex of a face incident on a lock or open boundary.
  // A collapse outside this set cannot edit those faces or introduce a
  // new neighbor of a protected vertex. Read only the original flags so
  // the mask grows by exactly one ring, independent of face order.
  vector<unsigned char> frozenRing() const {
    if (none_of(locked.begin(), locked.end(), [](auto l) { return l; }) &&
        find(boundary.begin(), boundary.end(), 1) == boundary.end())
      return {};
    vector<unsigned char> mask(x.size());
    for (Face h : f)
      if (any_of(h.begin(), h.end(), [&](Id v) { return locked[v] || boundary[v]; }))
        for (Id v : h)
          mask[v] = 1;
    return mask;
  }
  void simplifyBatches(Id stop, Id workers, const vector<unsigned char> &frozen) {
    poolSize = poolLimit(workers);
    Team team(poolSize);
    RefitPlan plan(*this);
    vector<Key> best(x.size());
    vector<double> cost(f.size() * 3);
    vector<Proposal> trials;
    auto price = [&](Id c) {
      auto [u, v] = minmax({vertex(c), vertex(c, 1)});
      // Apply the same exclusion on initial pricing and on every refit.
      cost[c] = !frozen.empty() && (frozen[u] || frozen[v])
                    ? DBL_MAX : options(u, v).v[0].cost;
    };
    auto minimum = [&](Id v) {
      Key k{DBL_MAX, none};
      for (Id c = head[v]; c != none; c = next[c]) {
        Key edge{cost[c], vertex(c, 1)};
        if (edge < k)
          k = edge;
      }
      return k;
    };
    team.run(Id(cost.size()), 1024, [&](Id first, Id last) {
      for (Id c = first; c < last; ++c)
        price(c);
    });
    team.run(Id(x.size()), 512, [&](Id first, Id last) {
      for (Id v = first; v < last; ++v)
        best[v] = minimum(v);
    });

    // A globally cheapest available edge is a mutual minimum (ties by ID).
    // Only vertices whose incident costs changed can create new mutual pairs.
    // Revalidate stale entries when their band reaches the front.
    map<int, vector<Id>> pending;
    auto mutual = [&](Id v) {
      return best[v].cost != DBL_MAX && best[best[v].corner].corner == v;
    };
    auto offer = [&](Id v) {
      if (mutual(v))
        pending[band(best[v].cost)].push_back(min(v, best[v].corner));
    };
    for (Id v = 0; v < x.size(); ++v)
      if (v < best[v].corner)
        offer(v);
    vector<Id> chosen;
    vector<uint64_t> winner(x.size());
    auto priority = [&](Id a) { return Key{best[a].cost, a}; };
    while (count >= stop + 2 && !pending.empty()) {
      auto it = pending.begin();
      int level = it->first;
      chosen.clear();
      // The serial rejection cache is still empty. Use changed for deduplication
      // until the serial phase starts, then restore its initial state.
      for (Id a : it->second)
        if (changed[a] != rounds + 1 && mutual(a) && a < best[a].corner &&
            band(best[a].cost) == level) {
          changed[a] = rounds + 1;
          chosen.push_back(a);
        }
      pending.erase(it);
      Id n = Id(chosen.size());
      if (!n)
        continue;
      Id cap = (count - stop) / 2;
      // Epoch in the high word avoids clearing the entire mesh on small bands.
      uint64_t epoch = uint64_t(rounds + 1) << 32;
      team.candidates(n);
      team.run(n, 128, [&](Id first, Id last) {
        for (Id i = first; i < last; ++i) {
          Id a = chosen[i];
          ring(a, best[a].corner, [&](Id v) {
            atomic_ref<uint64_t> slot(winner[v]);
            auto old = slot.load(memory_order_relaxed);
            while ((old < epoch || priority(a) < priority(Id(old))) &&
                   !slot.compare_exchange_weak(old, epoch | a, memory_order_relaxed)) {}
            return true;
          });
        }
      });
      // Keep winners in the prefix and re-offer displaced minima for a
      // future snapshot. Ring claims never depend on the order of threads.
      // Include cheaper incident edges that are not mutual minima yet.
      // Check the whole neighborhood, not only the two endpoints.
      vector<unsigned char> eligible(n);
      team.run(n, 128, [&](Id first, Id last) {
        for (Id i = first; i < last; ++i) {
          Id a = chosen[i];
          eligible[i] = ring(a, best[a].corner, [&](Id v) {
            return winner[v] == (epoch | a) && best[v].cost >= best[a].cost;
          });
        }
      });
      auto &retry = pending[level];
      Id size = 0;
      for (Id i = 0; i < n; ++i) {
        Id a = chosen[i];
        if (eligible[i])
          chosen[size++] = a;
        else
          retry.push_back(a);
      }
      if (size > cap) {
        nth_element(chosen.begin(), chosen.begin() + cap, chosen.begin() + size,
                    [&](Id a, Id b) { return priority(a) < priority(b); });
        // A selected collapse can still fail validation. Keep untested
        // candidates available if this is not the final round after all.
        retry.insert(retry.end(), chosen.begin() + cap, chosen.begin() + size);
        size = cap;
      }
      if (trials.size() < size)
        trials.resize(size);
      ++rounds;
      team.candidates(size);
      team.run(size, 32, [&](Id first, Id last) {
        for (Id i = first; i < last; ++i) {
          auto &p = trials[i];
          p.a = chosen[i];
          p.b = best[p.a].corner;
          p.key = priority(p.a);
          p.nextCost = DBL_MAX;
          p.ok = false;
          if (!link(p.a, p.b, p)) {
            ++p.linkReject;
            continue;
          }
          // A different price must compete again, even in the same band.
          // Equal-price positions can be checked in their original order.
          Options o = options(p.a, p.b);
          for (int j = 0; j < o.n; ++j) {
            if (o.v[j].cost < p.key.cost)
              continue;
            if (o.v[j].cost > p.key.cost) {
              p.nextCost = o.v[j].cost;
              break;
            }
            p.point = o.v[j].pos;
            if (valid(p.a, p.b, p.point, p)) {
              p.ok = true;
              p.position = j;
              p.bound();
              break;
            }
          }
        }
      });
      Conflicts conflicts(trials, size);
      vector<unsigned char> blocked(size);
      team.run(size, 32, [&](Id first, Id last) {
        for (Id i = first; i < last; ++i)
          if (trials[i].ok)
            blocked[i] = conflicts.blocked(trials[i]);
      });
      // Disjoint fans can still shrink the same shell. Reserve only the
      // winners, in stable proposal order, before releasing the workers.
      for (Id i = 0; i < size; ++i) {
        auto &p = trials[i];
        if (p.ok && !blocked[i] && !reserveVolume(p.a, p)) p.ok = false;
      }
      // No more reads of the snapshot. All writes are disjoint except for
      // the flags of leaves that contain faces from multiple proposals.
      team.run(size, 32, [&](Id first, Id last) {
        for (Id i = first; i < last; ++i) {
          auto &p = trials[i];
          if (!p.ok) {
            // Advance both half-edges together. Exhausted edges wait for
            // a neighborhood change or a replay in the serial tail.
            for (Id v : {p.a, p.b})
              for (Id c = head[v]; c != none; c = next[c])
                if (vertex(c, 1) == (v == p.a ? p.b : p.a))
                  cost[c] = p.nextCost;
          } else if (!blocked[i]) {
            replaceFan(p.a, p.b, p.point, p, true);
            for (Id h : p.star)
              atomic_ref<unsigned char>(plan.dirty[leaf[h]]).store(1, memory_order_relaxed);
            // A new fan can invalidate a prior rejection on an opposite
            // edge. Restore its cheapest position on both half-edges.
            for (auto &e : p.edits)
              for (Id c = 3 * e.id; c < 3 * e.id + 3; ++c) {
                double old = cost[c];
                price(c);
                if (old != cost[c] && vertex(c) != p.a && vertex(c, 1) != p.a)
                  cost[reverseEdge(c)] = cost[c];
              }
          }
          // No other selected star writes corners incident to these vertices.
          // Reuse link's scratch storage for the changed-minimum list.
          p.neighbors.clear();
          auto update = [&](Id v) {
            Key k = minimum(v);
            if (k.corner != best[v].corner || k.cost != best[v].cost)
              p.neighbors.push_back(v);
            best[v] = k;
          };
          if (!blocked[i]) {
            update(p.a);
            update(p.b);
            if (p.ok)
              for (Id c = head[p.a]; c != none; c = next[c])
                update(vertex(c, 1));
          }
        }
      });
      for (Id i = 0; i < size; ++i) {
        if (blocked[i])
          offer(trials[i].a);
        for (Id v : trials[i].neighbors)
          offer(v);
        crossReject += blocked[i];
        if (trials[i].ok && !blocked[i]) {
          count -= 2;
          ++bulkAccepted;
          ++accepted[trials[i].position];
        }
      }
      plan.update(*this, team);
    }
    fill(changed.begin(), changed.end(), 0);
    for (auto &p : trials) {
      linkReject += p.linkReject;
      turnReject += p.turnReject;
      hitReject += p.hitReject;
      queries += p.queries;
      tests += p.tests;
    }
  }
  Id poolSize = 1;
  void run(Id budget, Id workers = 1) {
    if (!budget)
      throw invalid_argument("budget");
    // Keep batch selection independent of the CPU quota, including one CPU.
    bool bulk = workers > 1 && !audit && f.size() > budget;
    auto start = chrono::steady_clock::now();
    init(budget, bulk);
    if (bulk) {
      auto ready = chrono::steady_clock::now();
      initMs = chrono::duration<double, milli>(ready - start).count();
      auto frozen = frozenRing();
      Id stop = max(budget, tail);
      // Small open inputs already start below the large-mesh handoff.
      // Reserve half their reduction for the serial boundary/seam pass.
      if (!frozen.empty() && count <= tail)
        stop = budget + (count - budget) / 2;
      if (count >= stop + 2)
        simplifyBatches(stop, workers, frozen);
      tailStart = count;
      bulkMs = chrono::duration<double, milli>(chrono::steady_clock::now() - ready).count();
      if (bulkAccepted) {
        auto rebuild = chrono::steady_clock::now();
        rebuildTail();
        rebuildMs = chrono::duration<double, milli>(chrono::steady_clock::now() - rebuild).count();
      }
      slot.resize(3 * f.size(), none);
      if (!frozen.empty())
        prepareSeams(budget);
      fillQueue();
    }
    Id checkpoint = count;
    while (count > budget) {
      if (heap.empty()) {
        if (count == checkpoint)
          break;
        checkpoint = count;
        fillQueue();
        if (heap.empty())
          break;
      }
      Id c = heap.front().corner;
      erase(c);
      Id a = vertex(c), b = vertex(c, 1);
      // Preserve the ID of the fixed seam even in the trial triangles.
      if (locked[b] == seam)
        swap(a, b);
      Id version = max(changed[a], changed[b]);
      bool topology = false;
      unsigned mask = cached(c, version, topology);
      if (topology) {
        ++skippedLink;
        continue;
      }
      Options o = options(a, b);
      if (mask == (1u << o.n) - 1) {
        skipped += o.n;
        continue;
      }
      if (!link(a, b)) {
        rejected[c].version = version;
        rejected[c].topology = true;
        linkReject++;
        continue;
      }
      if (!degreeOK()) {
        ++degreeReject;
        continue;
      }
      for (int i = 0; i < o.n; i++) {
        if (mask & (1u << i)) {
          ++skipped;
          continue;
        }
        Key k{o.v[i].cost, c};
        if (!heap.empty() && heap.front() < k) {
          push(k);
          break;
        }
        if (valid(a, b, o.v[i].pos)) {
          accepted[i]++;
          rejected.erase(c);
          apply(a, b, o.v[i].pos);
          break;
        }
        auto &r = rejected[c];
        r.version = version;
        if (blocker == none)
          r.local |= 1u << i;
        else
          r.external.push_back({i, blocker, f[blocker], coords(f[blocker])});
      }
    }
  }
};
} // namespace core
