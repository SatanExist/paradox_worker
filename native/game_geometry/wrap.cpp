#define NOMINMAX
#include "volume.hpp"
#include <dualmc.h>
#include <deque>
#include <fstream>
#include <iostream>
#include <atomic>
#include <thread>
#include "memory.hpp"
using namespace core;

#ifndef WRAP_RESOLUTION
#define WRAP_RESOLUTION 384
#endif
constexpr int resolution = WRAP_RESOLUTION, band = 3, padding = band + 2;
constexpr double offset = 1.0;
constexpr Id budget = 20000;
using Timer = chrono::steady_clock;

struct File {
  fstream fp;
  File(const char *path, ios::openmode mode) : fp(path, mode | ios::binary) {
    fp.exceptions(ios::failbit | ios::badbit);
  }
  template <class T> void read(T *ptr, size_t n = 1) {
    fp.read((char *)ptr, sizeof(T) * n);
  }
  template <class T> void write(const T *ptr, size_t n = 1) {
    fp.write((const char *)ptr, sizeof(T) * n);
  }
};
Mesh load(const char *path) {
  File file(path, ios::in);
  Id n, m;
  file.read(&n);
  file.read(&m);
  file.fp.seekg(0, ios::end);
  if (!n || !m || m >= none / 3 ||
      file.fp.tellg() != 8 + 12ull * (n + uint64_t(m)))
    throw invalid_argument("bad size");
  file.fp.seekg(8);
  Mesh s;
  s.x.resize(n);
  s.f.resize(m);
  s.count = m;
  s.locked.resize(n);
  file.read(s.x.data(), n);
  file.read(s.f.data(), m);
  for (auto v : s.x)
    if (!isfinite(sq(point(v))))
      throw invalid_argument("position");
  for (auto f : s.f) {
    for (auto i : f)
      if (i >= n)
        throw invalid_argument("index");
    if (!sq(s.tri(f).normal()))
      throw invalid_argument("zero area");
  }
  return s;
}
void save(const char *path, const Mesh &s) {
  File file(path, ios::out);
  Id sizes[] = {Id(s.x.size()), Id(s.f.size())};
  file.write(sizes, 2);
  file.write(s.x.data(), s.x.size());
  file.write(s.f.data(), s.f.size());
  file.fp.close();
}
struct Grid {
  P start;
  double h;
  array<int, 3> dims;
  size_t size() const { return size_t(dims[0]) * dims[1] * dims[2]; }
  static Grid around(const Mesh &s) {
    Box b;
    for (auto p : s.x)
      b.add(p);
    P span = point(b.hi) - point(b.lo);
    double h = max({span.x, span.y, span.z}) / resolution;
    Grid g{point(b.lo) - P{1, 1, 1} * (padding * h), h};
    for (int k = 0; k < 3; k++)
      g.dims[k] = int(ceil(span.axis(k) / h)) + 1 + 2 * padding;
    return g;
  }
};

P closest(P p, P a, P b, P c, P ab, P ac) {
  double d1 = dot(ab, p - a), d2 = dot(ac, p - a);
  if (d1 <= 0 && d2 <= 0)
    return a;
  double d3 = dot(ab, p - b), d4 = dot(ac, p - b);
  if (d3 >= 0 && d4 <= d3)
    return b;
  double vc = d1 * d4 - d3 * d2;
  if (vc <= 0 && d1 >= 0 && d3 <= 0)
    return a + ab * (d1 / (d1 - d3));
  double d5 = dot(ab, p - c), d6 = dot(ac, p - c);
  if (d6 >= 0 && d5 <= d6)
    return c;
  double vb = d5 * d2 - d1 * d6;
  if (vb <= 0 && d2 >= 0 && d6 <= 0)
    return a + ac * (d2 / (d2 - d6));
  double va = d3 * d6 - d5 * d4;
  if (va <= 0 && d4 >= d3 && d5 >= d6)
    return b + (c - b) * ((d4 - d3) / (d4 - d3 + d5 - d6));
  return a + (ab * vb + ac * vc) * (1 / (va + vb + vc));
}
struct Hit {
  double d2;
  Id face = none;
  P p{};
};
void nearest(const Mesh &s, Id i, P p, Hit &hit) {
  auto &node = s.tree[i];
  double lower = 0;
  for (int k = 0; k < 3; k++) {
    double d = p.axis(k) -
               clamp(p.axis(k), double(node.box.lo[k]), double(node.box.hi[k]));
    lower += d * d;
  }
  if (lower >= hit.d2)
    return;
  if (!node.count) {
    nearest(s, i + 1, p, hit);
    nearest(s, node.first, p, hit);
    return;
  }
  for (Id j = node.first; j < node.first + node.count; j++) {
    Id f = s.order[j];
    auto t = s.tri(s.f[f]);
    P q = closest(p, t.p[0], t.p[1], t.p[2], t.edge(0), t.p[2] - t.p[0]);
    double d2 = sq(q - p);
    if (d2 < hit.d2)
      hit = {d2, f, q};
  }
}

// Positive values only for empty samples reachable from a box wall.
// All other empty samples become solid, including deep interior voids.
void exterior(vector<float> &field, const Grid &g) {
  auto [nx, ny, nz] = g.dims;
  int plane = nx * ny;
  vector<unsigned char> outside(field.size());
  deque<int> queue;
  auto visit = [&](int i) {
    if (!outside[i] && field[i] > 0) {
      outside[i] = 1;
      queue.push_back(i);
    }
  };
  for (int z = 0; z < nz; z++)
    for (int y = 0; y < ny; y++)
      for (int x = 0; x < nx; x++)
        if (x == 0 || y == 0 || z == 0 || x == nx - 1 || y == ny - 1 ||
            z == nz - 1)
          visit(x + y * nx + z * plane);
  if (queue.empty())
    throw logic_error("no exterior");
  while (!queue.empty()) {
    int i = queue.front();
    queue.pop_front();
    int x = i % nx, y = i / nx % ny;
    if (x)
      visit(i - 1);
    if (x + 1 < nx)
      visit(i + 1);
    if (y)
      visit(i - nx);
    if (y + 1 < ny)
      visit(i + nx);
    if (i >= plane)
      visit(i - plane);
    if (i + plane < int(field.size()))
      visit(i + plane);
  }
  size_t cavities = 0, air = 0;
  for (size_t i = 0; i < field.size(); i++) {
    if (outside[i])
      air++;
    else if (field[i] > 0) {
      field[i] = -field[i];
      cavities++;
    }
  }
  cout << " exterior=" << air << " filled=" << cavities;
}
// The endpoints of every sign-changing grid edge are within offset+1
// steps of the input (distance is 1-Lipschitz). Flood fill cannot create
// an edge from a sealed positive sample to an exterior positive neighbor.
struct DistanceFace {
  XYZ a, b, c;
  P ab, ac;
  array<int, 3> lo, hi;
};

vector<float> udf(Mesh &s, Grid g, unsigned threads) {
  s.indexFaces();
  vector<float> field(g.size());
  const double radius = (offset + 1) * g.h, cap = radius * radius;
  const double minStep = resolution * FLT_EPSILON;
  const auto [nx, ny, nz] = g.dims;
  array<vector<double>, 3> axis;
  for (int k = 0; k < 3; ++k)
    for (int i = 0; i < g.dims[k]; ++i)
      axis[k].push_back(g.start.axis(k) + i * g.h);
  // An 8^3 block keeps all double minima in 4 KiB of private scratch.
  constexpr int side = 8;
  const int bx = (nx + side - 1) / side, by = (ny + side - 1) / side;
  const int blocks = bx * by * ((nz + side - 1) / side);
  threads =
      clamp(threads, 1u,
            min(unsigned(blocks), max(1u, thread::hardware_concurrency())));
  vector<size_t> counts(threads);
  {
    vector<DistanceFace> faces;
    faces.reserve(s.count);
    for (Id i : s.order) {
      auto [a, b, c] = s.coords(s.f[i]);
      DistanceFace t{a, b, c, point(b) - point(a), point(c) - point(a)};
      for (int k = 0; k < 3; ++k) {
        auto &v = axis[k];
        double low = min({a[k], b[k], c[k]}) - radius;
        double high = max({a[k], b[k], c[k]}) + radius;
        t.lo[k] = int(lower_bound(v.begin(), v.end(), low) - v.begin());
        t.hi[k] = int(upper_bound(v.begin(), v.end(), high) - v.begin());
      }
      faces.push_back(t);
    }
    atomic<int> next{0};
    auto worker = [&](unsigned id) {
      size_t active = 0;
      for (;;) {
        int block = next.fetch_add(1, memory_order_relaxed);
        if (block >= blocks)
          break;
        int x0 = (block % bx) * side, y0 = (block / bx % by) * side,
            z0 = (block / (bx * by)) * side;
        int x1 = min(x0 + side, nx), y1 = min(y0 + side, ny),
            z1 = min(z0 + side, nz);
        P lo{axis[0][x0], axis[1][y0], axis[2][z0]};
        P hi{axis[0][x1 - 1], axis[1][y1 - 1], axis[2][z1 - 1]};
        double best[side][side][side];
        for (auto &plane : best)
          for (auto &row : plane)
            fill_n(row, side, cap);
        auto visit = [&](auto &self, Id i) -> void {
          const auto &n = s.tree[i];
          double lower = 0;
          for (int k = 0; k < 3; ++k) {
            double gap =
                max({0., n.box.lo[k] - hi.axis(k), lo.axis(k) - n.box.hi[k]});
            lower += gap * gap;
          }
          if (lower >= cap)
            return;
          if (!n.count) {
            self(self, i + 1);
            self(self, n.first);
            return;
          }
          for (Id j = n.first; j < n.first + n.count; ++j) {
            const auto &t = faces[j];
            for (int z = max(z0, t.lo[2]); z < min(z1, t.hi[2]); ++z)
              for (int y = max(y0, t.lo[1]); y < min(y1, t.hi[1]); ++y)
                for (int x = max(x0, t.lo[0]); x < min(x1, t.hi[0]); ++x) {
                  P p{axis[0][x], axis[1][y], axis[2][z]};
                  P q = closest(p, point(t.a), point(t.b), point(t.c), t.ab,
                                t.ac);
                  auto &d = best[z - z0][y - y0][x - x0];
                  d = min(d, sq(q - p));
                }
          }
        };
        visit(visit, 0);
        for (int z = z0; z < z1; ++z)
          for (int y = y0; y < y1; ++y)
            for (int x = x0; x < x1; ++x) {
              double d2 = best[z - z0][y - y0][x - x0];
              active += d2 < cap;
              double d = sqrt(d2) / g.h - offset;
              field[(z * ny + y) * nx + x] =
                  float(d > 0 ? max(d, minStep) : min(d, -minStep));
            }
      }
      counts[id] = active;
    };
    vector<jthread> pool;
    for (unsigned i = 1; i < threads; ++i)
      pool.emplace_back(worker, i);
    worker(0);
  }
  cout << " h=" << g.h << " samples=" << g.size() << " threads=" << threads
       << " band=" << accumulate(counts.begin(), counts.end(), size_t{});
  exterior(field, g);
  return field;
}

Mesh extract(const Grid &g, const vector<float> &field) {
  vector<dualmc::Vertex> v;
  vector<dualmc::Quad> quads;
  auto [nx, ny, nz] = g.dims;
  dualmc::DualMC<float> dc;
  dc.build(field.data(), nx, ny, nz, 0.f, true, false, v, quads);
  Mesh s;
  for (auto p : v)
    s.x.push_back(pack(g.start + P{p.x, p.y, p.z} * g.h));
  s.f.reserve(2 * quads.size());
  for (auto quad : quads) {
    Id a = quad.i0, b = quad.i1, c = quad.i2, d = quad.i3;
    // Choose the split with the larger minimum triangle area.
    auto area2 = [&](Face h) { return sq(s.tri(h).normal()); };
    if (min(area2({a, b, c}), area2({a, c, d})) <
        min(area2({b, c, d}), area2({b, d, a}))) {
      swap(a, b);
      swap(b, c);
      swap(c, d);
    }
    s.f.push_back({a, b, c});
    s.f.push_back({a, c, d});
  }
  double volume6 = 0;
  for (auto h : s.f)
    volume6 += dot(s.pos(h[0]), s.tri(h).normal());
  if (!volume6 || !isfinite(volume6))
    throw logic_error("empty wrap");
  if (volume6 < 0)
    for (auto &h : s.f)
      swap(h[1], h[2]);
  cout << " volume=" << abs(volume6) / 6;
  return s;
}

Mesh reduceMesh(Mesh &s) {
  constexpr Id workers = 20;
  s.run(budget, workers);
  vector<Id> index(s.x.size(), none);
  Mesh out;
  for (auto h : s.f)
    if (h[0] != none) {
      for (Id &v : h) {
        if (index[v] == none) {
          index[v] = Id(out.x.size());
          out.x.push_back(s.x[v]);
        }
        v = index[v];
      }
      out.f.push_back(h);
    }
  if (out.f.size() != s.count || !s.count)
    throw logic_error("count");
  cout << " threads=" << s.poolSize << " rounds=" << s.rounds
       << " bulkAccepted=" << s.bulkAccepted << " crossReject=" << s.crossReject
       << " tailStart=" << s.tailStart << " initMs=" << s.initMs
       << " bulkMs=" << s.bulkMs << " rebuildMs=" << s.rebuildMs
       << " indexed=" << s.order.size() << " nodes=" << s.tree.size();
  cout << " link=" << s.linkReject << " turn=" << s.turnReject
       << " contact=" << s.hitReject;
  return out;
}

void project(Mesh &s, Mesh &source) {
  source.indexFaces();
  double maxDistance = Grid::around(source).h * band;
  s.init(budget);
  VolumeGuard volumes(s);
  Id volumeReject = 0;
  Id moved = 0, tooFar = 0, wrongSide = 0, blocked = 0;
  for (Id v = 0; v < s.x.size(); v++) {
    P p = s.pos(v);
    Hit hit{maxDistance * maxDistance};
    nearest(source, 0, p, hit);
    if (hit.face == none) {
      tooFar++;
      continue;
    }
    P n{};
    s.edits.clear();
    for (Id c = s.head[v]; c != none; c = s.next[c]) {
      Id i = c / 3;
      s.edits.push_back({i, s.f[i]});
      n = n + s.tri(s.f[i]).normal();
    }
    P m = source.tri(source.f[hit.face]).normal();
    if (dot(m, n) <= 0 || dot(m, n) < .5 * sqrt(sq(m) * sq(n))) {
      wrongSide++;
      continue;
    }
    bool accepted = false;
    for (double scale : {1., .5, .25}) {
      XYZ trial = pack(p + (hit.p - p) * scale);
      if (trial == s.x[v] || !s.valid(v, none, trial))
        continue;
      if (!volumes.accept(s, v, trial)) {
        ++volumeReject;
        continue;
      }
      s.x[v] = trial;
      for (auto &e : s.edits)
        s.refitPath(e.id);
      accepted = true;
      break;
    }
    if (accepted)
      moved++;
    else
      blocked++;
  }
  cout << " moved=" << moved << " tooFar=" << tooFar << " normals=" << wrongSide
       << " blocked=" << blocked << " volumeReject=" << volumeReject
       << " turn=" << s.turnReject << " contact=" << s.hitReject;
}

void audit(Mesh &s) {
  s.indexFaces();
  s.head.assign(s.x.size(), none);
  s.next.resize(3 * s.count);
  for (Id c = 0; c < 3 * s.count; c++)
    s.attach(c);
  size_t issues = 0;
  // Each vertex must have exactly one closed oriented fan.
  for (Id v = 0; v < s.x.size(); v++) {
    Id degree = 0;
    for (Id c = s.head[v]; c != none; c = s.next[c])
      degree++;
    Id start = s.head[v], c = start;
    if (!degree) {
      issues++;
      continue;
    }
    do {
      Id rev = s.reverseEdge(c);
      if (rev == none || !degree) {
        issues++;
        break;
      }
      c = 3 * (rev / 3) + (rev + 1) % 3;
      --degree;
    } while (c != start);
    if (degree)
      issues++;
  }
  size_t pairs = 0;
  for (Id i = 0; i < s.count; i++) {
    Face h = s.f[i];
    Triangle t = s.tri(h);
    Box box;
    for (Id v : h)
      box.add(s.x[v]);
    auto scan = [&](auto &visit, Id k) -> void {
      const Node &n = s.tree[k];
      if (!n.box.meets(box))
        return;
      if (!n.count) {
        visit(visit, k + 1);
        visit(visit, n.first);
        return;
      }
      for (Id p = n.first; p < n.first + n.count; p++) {
        Id j = s.order[p];
        if (j <= i)
          continue;
        auto other = s.tri(s.f[j]);
        if (t.bounds().meets(other.bounds()) && conflict(h, t, s.f[j], other)) {
          if (pairs < 5)
            cerr << i << "," << j << " ";
          ++pairs;
        }
      }
    };
    scan(scan, 0);
  }
  cout << " fan_errors=" << issues << " pairs=" << pairs;
}
void report(Timer::time_point t) {
  double ms = chrono::duration<double, milli>(Timer::now() - t).count();
  double peak = peakMiB();
  cout << " ms=" << ms << " MiB=" << peak;
}
void test() {
  // Two disjoint tetrahedra. The thick one must never mask inversion of
  // the thin one, even when all incident face normals pass the old guard.
  Mesh m;
  for (float z : {0.f, 1.f}) {
    Id v = Id(m.x.size());
    m.x.insert(
        m.x.end(),
        {{0, 0, z}, {1, 0, z}, {0, 1, z}, {.25f, .25f, z == 0 ? .01f : 1.25f}});
    for (Face h :
         {Face{0, 2, 1}, Face{0, 1, 3}, Face{1, 2, 3}, Face{2, 0, 3}}) {
      for (auto &id : h)
        id += v;
      m.f.push_back(h);
    }
  }
  m.locked.resize(m.x.size());
  m.init(budget);
  VolumeGuard guard(m);
  for (Id c = m.head[3]; c != none; c = m.next[c])
    m.edits.push_back({c / 3, m.f[c / 3]});
  XYZ flip{.25f, .25f, -.01f};
  if (!m.valid(3, none, flip) || guard.accept(m, 3, flip) ||
      guard.accept(m, 3, {.25f, .25f, 0}) ||
      !guard.accept(m, 3, {.25f, .25f, .005f}))
    throw logic_error("volume guard regression");
  m.x[3][2] = .005f;
  if (guard.accept(m, 3, {.25f, .25f, 0}))
    throw logic_error("stale signed volume");
  Grid g{{}, 1, {7, 7, 7}};
  vector<float> a(g.size(), 1);
  for (int i = 0; i < 343; i++) {
    int d = max({abs(i % 7 - 3), abs(i / 7 % 7 - 3), abs(i / 49 - 3)});
    if (d == 1)
      a[i] = -1;
  }
  exterior(a, g);
  if (a[171] >= 0 || a[0] <= 0)
    throw logic_error("interior classification");
  auto s = extract(g, a);
  s.count = Id(s.f.size());
  if (!s.count)
    throw logic_error("empty test");
  audit(s);
}
int main(int argc, char **argv) try {
  if (argc != 2 && !(argc == 3 && string(argv[1]) == "udf"))
    return 1;
  string stage = argv[1];
  if (stage == "test") {
    test();
    return 0;
  }
  if (stage == "udf") {
    auto s = load("input.bin");
    auto start = Timer::now();
    auto g = Grid::around(s);
    auto field =
        udf(s, g, argc == 3 ? stoul(argv[2]) : thread::hardware_concurrency());
    report(start);
    File file("field.bin", ios::out);
    file.write(&g);
    file.write(field.data(), field.size());
    file.fp.close();
    return 0;
  }
  Mesh out;
  const char *path = nullptr;
  if (stage == "dualmc") {
    Grid g;
    File file("field.bin", ios::in);
    file.read(&g);
    for (auto d : g.dims)
      if (d <= 0 || d > resolution + 2 * padding + 2)
        throw invalid_argument("dims");
    vector<float> field(g.size());
    file.read(field.data(), field.size());
    auto start = Timer::now();
    out = extract(g, field);
    report(start);
    path = "shell.bin";
  } else if (stage == "qem") {
    auto s = load("shell.bin");
    auto start = Timer::now();
    out = reduceMesh(s);
    report(start);
    path = "qem.bin";
  } else if (stage == "project") {
    auto source = load("input.bin");
    out = load("qem.bin");
    auto start = Timer::now();
    project(out, source);
    report(start);
    path = "final.bin";
  } else if (stage == "shell.bin" || stage == "qem.bin" ||
             stage == "final.bin") {
    auto s = load(argv[1]);
    audit(s);
    return 0;
  } else
    return 1;
  cout << " vertices=" << out.x.size() << " faces=" << out.f.size();
  save(path, out);
  return 0;
} catch (const exception &e) {
  cerr << e.what();
  return 1;
}
