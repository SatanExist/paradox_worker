#include "../core.hpp"
#include <cassert>
using namespace core;

int main(){
  // Two overlapping rays through a shared vertex. Translated and
  // rescaled by a power of two from the failed float32 regression.
  P p0[]={{591858,-423838,162796},{0,-403984,-100996},{0,0,0},
          {-210528,-1285371,-312822},{0,-714744,-178686}};
  auto tri=[&](Face h){return Triangle{p0[h[0]],p0[h[1]],p0[h[2]]};};
  Face u0{3,4,2};
  for (Face v:{Face{1,0,2},Face{0,1,4}}){
    assert(conflict(v,tri(v),u0,tri(u0)));
    assert(conflict(u0,tri(u0),v,tri(v)));
  }
}
