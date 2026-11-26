// CGAL isotropic remeshing (Botsch & Kobbelt, CGAL 6.0.1) with the ring edges constrained, as tools_artist/cgal_rings3.py
// runs it through the CGAL Python bindings, plus one change: the projection back onto the input surface is checked
// like CGAL already checks its other three moves (split/collapse/flip use check_normals, tangential relaxation halves
// a move that inverts a face up to 5 times, then cancels it). CGAL's own projection step has no such check
// (remesh_impl.h project_to_surface), and a vertex projected to the closest input point across a crease or onto a
// touching sheet folds two neighbours back to back; QuadWild's cleanup cuts such folds open -> holes in the quads.
//
// remesh_guard in.off rings.txt edge iterations mode out.txt
//   rings.txt: one constrained edge per line, "i j" = vertex indices of in.off
//   mode: plain (default projection = the Python bindings), noproj (no projection), guard (checked projection)
//   out.txt: "v x y z" and "f a b c" lines, coordinates with 17 significant digits
#include <CGAL/Exact_predicates_inexact_constructions_kernel.h>
#include <CGAL/Polyhedron_3.h>
#include <CGAL/Polygon_mesh_processing/remesh.h>
#include <CGAL/AABB_tree.h>
#include <CGAL/AABB_traits_3.h>
#include <CGAL/AABB_face_graph_triangle_primitive.h>
#include <CGAL/boost/graph/helpers.h>
#include <CGAL/IO/OFF.h>
#include <boost/property_map/property_map.hpp>
#include <fstream>
#include <iostream>
#include <iomanip>
#include <map>
#include <set>
#include <string>
#include <vector>

typedef CGAL::Exact_predicates_inexact_constructions_kernel K;
typedef K::Point_3 Point;
typedef K::Vector_3 Vector;
typedef CGAL::Polyhedron_3<K> Mesh;
typedef boost::graph_traits<Mesh>::vertex_descriptor vertex_descriptor;
typedef boost::graph_traits<Mesh>::halfedge_descriptor halfedge_descriptor;
typedef boost::graph_traits<Mesh>::edge_descriptor edge_descriptor;
typedef boost::graph_traits<Mesh>::face_descriptor face_descriptor;
typedef CGAL::AABB_face_graph_triangle_primitive<Mesh> Primitive;
typedef CGAL::AABB_traits_3<K, Primitive> Traits;
typedef CGAL::AABB_tree<Traits> Tree;
namespace PMP = CGAL::Polygon_mesh_processing;

static Vector normal(const Mesh& m, face_descriptor f) {
  halfedge_descriptor h = halfedge(f, m);
  const Point& a = source(h, m)->point(); const Point& b = target(h, m)->point();
  const Point& c = target(next(h, m), m)->point();
  return CGAL::cross_product(b - a, c - a);
}

// CGAL's check_normals(v) without patches: the faces around v pairwise in sequence must keep a positive dot product
static bool normals_ok(const Mesh& m, vertex_descriptor v) {
  bool init = false; Vector prev;
  for (halfedge_descriptor h : halfedges_around_target(halfedge(v, m), m)) {
    if (is_border(h, m)) continue;
    Vector n = normal(m, face(h, m));
    if (n == CGAL::NULL_VECTOR) continue;
    if (init && n * prev <= 0.) return false;
    prev = n; init = true;
  }
  return true;
}

// constrained edges stay constrained when split: a property map that the remesher writes into
struct ECM {
  std::set<edge_descriptor>* s;
  friend bool get(const ECM& m, edge_descriptor e) { return m.s->count(e) > 0; }
  friend void put(const ECM& m, edge_descriptor e, bool b) { if (b) m.s->insert(e); else m.s->erase(e); }
  typedef edge_descriptor key_type; typedef bool value_type; typedef bool reference; typedef boost::read_write_property_map_tag category;
};

static double cosang(const Vector& a, const Vector& b) {
  double la = a.squared_length(), lb = b.squared_length();
  return (la == 0. || lb == 0.) ? 1. : (a * b) / std::sqrt(la * lb);
}

// A fold is two neighbours back to back (normals' cosine < -0.99, QuadWild's own test in RemoveFolds). Moving v changes
// its incident faces, so a fold can appear on any edge of those faces, also the far edge opposite v (between an
// incident face and a face that does not touch v) - CGAL's check_normals only compares faces around v.
static const double FOLD_COS = -0.99;
struct Ring_state { std::vector<Vector> n_inc; std::vector<double> cos_edges; };
static Ring_state ring_state(const Mesh& m, vertex_descriptor v) {
  Ring_state s;
  for (halfedge_descriptor h : halfedges_around_target(halfedge(v, m), m)) {
    if (is_border(h, m)) continue;
    face_descriptor f = face(h, m); Vector nf = normal(m, f); s.n_inc.push_back(nf);
    for (halfedge_descriptor g : halfedges_around_face(halfedge(f, m), m)) {
      halfedge_descriptor o = opposite(g, m);
      if (is_border(o, m)) continue;
      s.cos_edges.push_back(cosang(nf, normal(m, face(o, m))));
    }
  }
  return s;
}
// the move is fine if no incident face turns over and no edge of the incident faces becomes a fold that was not one
static bool move_ok(const Ring_state& before, const Ring_state& after) {
  for (std::size_t i = 0; i < before.n_inc.size(); ++i)
    if (cosang(before.n_inc[i], after.n_inc[i]) <= 0.) return false;
  for (std::size_t i = 0; i < before.cos_edges.size(); ++i)
    if (after.cos_edges[i] < FOLD_COS && before.cos_edges[i] >= FOLD_COS) return false;
  return true;
}

// no fold on any edge of the faces around v (the same test as fold_free in the patched remesh_impl.h)
static bool fold_free(const Mesh& m, vertex_descriptor v) {
  for (halfedge_descriptor h : halfedges_around_target(halfedge(v, m), m)) {
    if (is_border(h, m)) continue;
    face_descriptor f = face(h, m); Vector nf = normal(m, f);
    for (halfedge_descriptor g : halfedges_around_face(halfedge(f, m), m)) {
      halfedge_descriptor o = opposite(g, m);
      if (!is_border(o, m) && cosang(nf, normal(m, face(o, m))) < FOLD_COS) return false;
    }
  }
  return true;
}

// tangential relaxation: CGAL calls this with v already at the new place and halves the move while it returns false
struct Fold_free_move {
  const Mesh* m;
  bool operator()(vertex_descriptor v, const Point&, const Point&) const { return fold_free(*m, v); }
};

struct Guarded_projection {
  Mesh* m; const Tree* tree;
  Point operator()(vertex_descriptor v) const {
    const Point p0 = v->point();
    const Ring_state s0 = ring_state(*m, v);
    const Point q = tree->closest_point(p0);
    const Vector move = q - p0;
    double frac = 1.;
    v->point() = q;
    while (frac > 0.03 && !(normals_ok(*m, v) && move_ok(s0, ring_state(*m, v)) && fold_free(*m, v))) {   // CGAL's halving
      frac *= 0.5; v->point() = p0 + frac * move;
    }
    Point r = frac <= 0.03 ? p0 : v->point();
    v->point() = p0;                                     // the remesher writes the returned point itself
    return r;
  }
};

int main(int argc, char** argv) {
  if (argc != 7) { std::cerr << "usage: remesh_guard in.off rings.txt edge iterations plain|noproj|guard out.txt\n"; return 2; }
  const std::string mode = argv[5];
  Mesh mesh;
  { std::ifstream in(argv[1]); if (!CGAL::IO::read_OFF(in, mesh)) { std::cerr << "cannot read " << argv[1] << "\n"; return 1; } }
  std::vector<vertex_descriptor> vid; for (vertex_descriptor v : vertices(mesh)) vid.push_back(v);
  std::set<std::pair<std::size_t, std::size_t>> ring;
  { std::ifstream in(argv[2]); std::size_t i, j; while (in >> i >> j) ring.insert({std::min(i, j), std::max(i, j)}); }
  std::map<vertex_descriptor, std::size_t> idx; for (std::size_t i = 0; i < vid.size(); ++i) idx[vid[i]] = i;
  std::set<edge_descriptor> constrained;
  for (edge_descriptor e : edges(mesh)) {
    std::size_t a = idx[source(e, mesh)], b = idx[target(e, mesh)];
    if (ring.count({std::min(a, b), std::max(a, b)})) constrained.insert(e);
  }
  std::cout << "constrained edges " << constrained.size() << " of " << ring.size() << std::endl;
  ECM ecm{&constrained};
  const double edge = std::stod(argv[3]); const unsigned iters = (unsigned)std::stoul(argv[4]);
  Mesh input(mesh);                                      // the surface to project on (the default does the same)
  Tree tree(faces(input).first, faces(input).second, input); tree.accelerate_distance_queries();
  std::vector<face_descriptor> fs(faces(mesh).first, faces(mesh).second);
  if (mode == "plain")
    PMP::isotropic_remeshing(fs, edge, mesh, PMP::parameters::number_of_iterations(iters).edge_is_constrained_map(ecm).protect_constraints(false));
  else if (mode == "noproj")
    PMP::isotropic_remeshing(fs, edge, mesh, PMP::parameters::number_of_iterations(iters).edge_is_constrained_map(ecm).protect_constraints(false).do_project(false));
  else if (mode.rfind("guard", 0) == 0)                 // guard, or guard_no<step> for checks
    PMP::isotropic_remeshing(fs, edge, mesh, PMP::parameters::number_of_iterations(iters).edge_is_constrained_map(ecm).protect_constraints(false)
                             .allow_move_functor(Fold_free_move{&mesh})
                             .projection_functor(Guarded_projection{&mesh, &tree})
                             .do_split(mode != "guard_nosplit").do_collapse(mode != "guard_nocollapse")
                             .do_flip(mode != "guard_noflip").number_of_relaxation_steps(mode == "guard_norelax" ? 0 : 1)
                             .do_project(mode != "guard_noproj"));
  else { std::cerr << "unknown mode " << mode << "\n"; return 2; }
  std::ofstream out(argv[6]); out << std::setprecision(17);
  std::map<vertex_descriptor, std::size_t> oid; std::size_t n = 0;
  for (vertex_descriptor v : vertices(mesh)) { oid[v] = n++; out << "v " << v->point().x() << " " << v->point().y() << " " << v->point().z() << "\n"; }
  for (face_descriptor f : faces(mesh)) {
    halfedge_descriptor h = halfedge(f, mesh);
    out << "f " << oid[source(h, mesh)] << " " << oid[target(h, mesh)] << " " << oid[target(next(h, mesh), mesh)] << "\n";
  }
  std::cout << "REMESH OK " << mode << " vertices " << n << " faces " << fs.size() << std::endl;
  return 0;
}
