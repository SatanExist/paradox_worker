#define NOMINMAX
#include "core.hpp"
#include <fstream>
#include <iostream>
#include "memory.hpp"

using namespace core;
int main(int argc, char **argv) try {
  bool parallel = argc == 4 && string(argv[3]) == "--parallel";
  if (argc != 3 && !parallel)
    return 1;
  ifstream in(argv[1], ios::binary);
  in.exceptions(ios::failbit | ios::badbit);
  Id header[5];
  in.read((char *)header, sizeof header);
  auto [version, n, m, budget, test] = header;
  in.seekg(0, ios::end);
  if (version != 44 || !n || !m || m >= none / 3 ||
      in.tellg() != 20 + 13ull * n + 12ull * m)
    throw invalid_argument("header");
  in.seekg(20);
  Mesh s;
  s.x.resize(n);
  s.f.resize(m);
  s.locked.resize(n);
  s.audit = test != 0;
  in.read((char *)s.x.data(), 12ull * n);
  in.read((char *)s.f.data(), 12ull * m);
  in.read((char *)s.locked.data(), n);
  auto start = chrono::steady_clock::now();
  s.run(budget, parallel ? 20 : 1);
  vector<Id> index(n, none), source, ids;
  vector<XYZ> x;
  vector<Face> f;
  for (Id i = 0; i < s.f.size(); i++)
    if (s.f[i][0] != none) {
      Face h = s.f[i];
      for (Id &v : h) {
        Id original = s.sourceVertex(v);
        if (index[original] == none) {
          index[original] = Id(x.size());
          x.push_back(s.x[v]);
        }
        v = index[original];
      }
      f.push_back(h);
      ids.push_back(s.sourceFace(i));
    }
  if (!s.count || s.count != f.size())
    throw logic_error("count");
  for (Id i = 0; i < n; i++) {
    Id j = i;
    while (s.representative[j] != j)
      j = s.representative[j];
    source.push_back(index[j]);
  }
  double ms =
      chrono::duration<double, milli>(chrono::steady_clock::now() - start)
          .count();
  double peak = peakMiB();
  ofstream out(argv[2], ios::binary);
  out.exceptions(ios::failbit | ios::badbit);
  Id sizes[] = {Id(x.size()), s.count};
  out.write((char *)sizes, 8);
  out.write((char *)x.data(), 12 * x.size());
  out.write((char *)f.data(), 12 * f.size());
  out.write((char *)ids.data(), 4 * f.size());
  out.write((char *)source.data(), 4 * n);
  out.close();
  cout << (s.count <= budget ? "target_reached" : "blocked") << " " << ms << " "
       << peak << " " << s.linkReject << " "
       << s.turnReject << " " << s.hitReject << " " << s.queries << " "
       << s.tests;
  for (auto i : s.accepted)
    cout << " " << i;
  cout << " " << s.skipped << " " << s.skippedLink;
  cout << " " << s.degreeReject << " " << s.seamCandidates << " "
       << s.seamAccepted;
  if (parallel)
    cout << " " << s.bulkAccepted << " " << s.tailStart << " " << s.rebuildMs
         << " " << count(s.boundary.begin(), s.boundary.end(), 1);
  return 0;
} catch (const exception &e) {
  cerr << e.what();
  return 1;
}
