#include "../core.hpp"
#include <cassert>
using namespace core;

int main() {
  Mesh s;
  // Two copies of vertex zero. A third face across the same geometric
  // edge would raise its incidence from two to three.
  s.locked={Mesh::seam,Mesh::seam,0,0,0,0};
  s.owner={{0,0},{1,0}};
  s.degrees[{0,2}]=2;
  s.edits.push_back({0,{1,2,3}});
  assert(!s.degreeOK());
  s.degrees[{0,2}]=1;
  assert(s.degreeOK());
  s.updateDegree();
  assert(s.degrees.at({0,2})==2);
}
