#include "../core.hpp"
#include <cassert>
using namespace core;

int main() {
  // Almost flat tetrahedron with a subdivided edge to its apex. Moving
  // the apex through the base barely changes individual face normals.
  for (bool reverse : {false, true}) {
    Mesh m;
    m.x = {{-1,-1,0},{1,-1,0},{0,1,0},{0,0,.01f},{0,.5f,.005f}};
    m.f = {{0,2,1},{0,1,3},{1,2,4},{1,4,3},{2,0,4},{4,0,3}};
    if (reverse) for (auto &h : m.f) swap(h[1], h[2]);
    m.locked.resize(m.x.size());
    m.init(4);
    assert(m.link(3,4));
    XYZ inverted{0,0,-.01f};
    Trial local;
    assert(m.link(3,4,local) && m.valid(3,4,inverted,local));
    assert(!m.reserveVolume(3,local));
    assert(!m.valid(3,4,inverted));
    assert(!m.valid(3,4,{0,0,0}));
    assert(m.valid(3,4,{0,0,.005f}));
    m.apply(3,4,{0,0,.005f});
    assert(m.count == 4 && m.volumes[0].positive() != reverse);
    // Two changes can each preserve the snapshot sign but fail together.
    Trial t;
    t.volumeChange.add((reverse ? 1 : -1) * .015);
    assert(m.reserveVolume(3,t));
    assert(!m.reserveVolume(3,t));
  }
}
