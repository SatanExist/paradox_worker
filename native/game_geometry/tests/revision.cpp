#include "../core.hpp"
#include <cassert>
using namespace core;

int main() {
  Mesh s;
  s.x={{0,0,0},{1,0,0},{0,1,0},{0,0,0},{-1,0,0},{0,-1,0}};
  s.locked={1,0,0,1,0,0};
  Face a{0,1,2}, b{3,4,5};
  auto hit=[&]{return s.intersects(a,s.tri(a),b,s.tri(b));};
  assert(hit()); // arbitrary identical locked positions are not a seam
  s.locked[0]=s.locked[3]=Mesh::seam;
  assert(!hit());
  s.x[4]={.25f,.25f,0};
  assert(hit()); // overlap beyond the shared vertex
  s.x[4]=s.x[1];
  s.locked[4]=s.locked[1]=Mesh::seam;
  assert(!hit());
  s.x[5]={0,.5f,0};
  assert(hit()); // overlap beyond the shared edge
  swap(b[0],b[1]);
  assert(hit());
  s.x[5]={0,-1,0};
  assert(!hit());
  s.f={a,b};
  auto &r=s.rejected[0];
  r.version=5;
  r.local=1;
  r.external.push_back({1,1,b,s.coords(b)});
  bool topology=false;
  assert(s.cached(0,5,topology)==3);
  s.x[5][2]=.5f;
  assert(s.cached(0,5,topology)==1);
  assert(s.cached(0,6,topology)==0);
}
