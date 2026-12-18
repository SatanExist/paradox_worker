// Read only the prepared mesh, its copy provenance and the EXP-043 views.
#include "detector43.hpp"
#include <map>
#include <stdexcept>

using namespace std;

int main(int argc, char **argv) try {
  if (argc != 2)
    return 1;
  ifstream mesh("input.bin", ios::binary), copies("copies.bin", ios::binary);
  for (auto *file : {&mesh, &copies})
    file->exceptions(ios::badbit | ios::failbit);
  int n, m;
  mesh.read((char *)&n, sizeof n).read((char *)&m, sizeof m);
  if (n <= 0 || m <= 0)
    throw invalid_argument("empty mesh");
  vector<Point> x(n);
  vector<int> owner(n);
  copies.read((char *)owner.data(), n * sizeof(int));
  Patch bounds{};
  for (int i = 0; i < n; ++i) {
    float a[3];
    mesh.read((char *)a, sizeof a);
    x[i] = {a[0], a[1], a[2]};
    if (!i)
      bounds.lo = bounds.hi = x[i];
    bounds.include(x[i]);
  }
  vector<Face> faces(m);
  mesh.read((char *)faces.data(), m * sizeof(Face));
  vector<int> degree(n);
  for (int v : owner)
    ++degree.at(v);
  map<pair<int,int>, int> edges;
  map<int, vector<int>> stars;
  for (int i = 0; i < m; ++i) {
    const auto &h = faces[i];
    for (int j = 0; j < 3; ++j) {
      int a = owner.at(h[j]), b = owner.at(h[(j+1)%3]);
      if (degree[a] > 1)
        stars[a].push_back(i);
      if (degree[a] > 1 && degree[b] > 1)
        ++edges[minmax(a,b)];
    }
  }
  map<int, vector<int>> line;
  int over = 0;
  for (auto &[edge, count] : edges)
    if (count > 2) {
      ++over;
      auto [a,b] = edge;
      line[a].push_back(b);
      line[b].push_back(a);
    }

  // Keep the original iteration order. Only these points can reach check().
  erase_if(line, [](const auto &entry) { return entry.second.size() != 2; });
  cout << "overloaded=" << over << " candidates=" << line.size();
  if (line.empty()) {
    cout << " maps=0 rays=0 probes=0 pits=0 gaps=0 route=A\n";
    return 0;
  }

  // Match Mesh::camera without constructing the historical QSlim replay.
  ifstream views(argv[1]);
  views.exceptions(ios::badbit | ios::failbit);
  Point center = (bounds.hi + bounds.lo)*.5, d = bounds.hi - bounds.lo;
  double span = max({d.x,d.y,d.z});
  local::Detector detector;
  constexpr int viewCount = 26;
  for (int i = 0; i < viewCount; ++i) {
    Point normal;
    views >> normal.x >> normal.y >> normal.z;
    normal = unit(normal);
    Point r = unit(cross(abs(normal.y)<.9 ? Point{0,1,0} : Point{0,0,-1}, normal));
    detector.add({r, cross(normal,r), normal, center, local::grid/span,
                  (local::size-1)*.5}, x, faces);
  }

  int checks = 0;
  for (auto &[drop, neighbors] : line) {
    for (int keep : neighbors) {
      Patch p{};
      p.lo = p.hi = x[keep];
      for (int id : stars.at(drop)) {
        auto h = faces[id];
        Tri t{x[h[0]], x[h[1]], x[h[2]]};
        p.before.push_back(t);
        bool removed = false;
        for (int j = 0; j < 3; ++j) {
          p.include(t[j]);
          removed |= owner[h[j]] == keep;
          if (owner[h[j]] == drop)
            t[j] = x[keep];
        }
        if (!removed)
          p.after.push_back(t);
      }
      ++checks;
      detector.check(p);
      if (!detector.alerts.empty())
        break;
      // Detector::check commits occluder counts, even for one silent gap.
      // Undo this isolated trial before considering another direction.
      p.before.swap(p.after);
      detector.check(p);
      if (!detector.alerts.empty())
        throw logic_error("inconsistent rollback");
    }
    if (!detector.alerts.empty())
      break;
  }
  int pits = 0;
  for (auto &a : detector.alerts)
    pits += a.pit;
  cout << " maps=" << viewCount << " rays=" << detector.count()
       << " probes=" << checks << " pits=" << pits
       << " gaps=" << detector.alerts.size()-pits
       << " route=" << (detector.alerts.empty() ? "A" : "B") << '\n';
} catch (const exception &e) {
  cerr << e.what() << '\n';
  return 1;
}
