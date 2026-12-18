#pragma once
#include <algorithm>
#include <array>
#include <cmath>
#include <vector>

// The index uses welded vertex IDs. One BVH per batch. Dirty leaves and
// ancestors are refitted after EACH accepted edit, including within a batch.
namespace spatial {
using Id = unsigned;
using Face = std::array<Id,3>;
struct Point {
    double x,y,z;
    Point operator-(Point b) const { return {x-b.x,y-b.y,z-b.z}; }
    double axis(int k) const { return k==0 ? x : (k==1 ? y : z); }
};
inline double dot(Point a,Point b){return a.x*b.x+a.y*b.y+a.z*b.z;}
inline Point cross(Point a,Point b){return {a.y*b.z-a.z*b.y,a.z*b.x-a.x*b.z,a.x*b.y-a.y*b.x};}
struct Bounds {
    Point lo{1e30,1e30,1e30}, hi{-1e30,-1e30,-1e30};
    void add(Point p){
        lo={std::min(lo.x,p.x),std::min(lo.y,p.y),std::min(lo.z,p.z)};
        hi={std::max(hi.x,p.x),std::max(hi.y,p.y),std::max(hi.z,p.z)};
    }
    void merge(const Bounds& b){ if(b.lo.x<=b.hi.x){add(b.lo);add(b.hi);} }
    bool meets(const Bounds& b) const {
        return hi.x>=b.lo.x && lo.x<=b.hi.x && hi.y>=b.lo.y && lo.y<=b.hi.y && hi.z>=b.lo.z && lo.z<=b.hi.z;
    }
};
struct Triangle {
    Point p[3];
    Bounds bounds() const { Bounds b; for(Point a:p)b.add(a); return b; }
    Point edge(int i) const {return p[(i+1)%3]-p[i];}
    Point normal() const {return cross(edge(0),p[2]-p[0]);}
};

// Separating axes, including axes in the plane of coplanar faces. This is
// a floating-point filter, not an exact predicate. CGAL is the independent judge.
inline bool separate(Point n,const Triangle& a,const Triangle& b){
    const Point o=a.p[0];
    double i=dot(n,a.p[1]-o), j=dot(n,a.p[2]-o);
    double x=dot(n,b.p[0]-o), y=dot(n,b.p[1]-o), z=dot(n,b.p[2]-o);
    return std::max({0.,i,j})<std::min({x,y,z}) || std::min({0.,i,j})>std::max({x,y,z});
}
inline bool overlaps(const Triangle& a,const Triangle& b){
    Point n=a.normal(), m=b.normal();
    if(separate(n,a,b)||separate(m,b,a))return false;
    for(int i=0;i<3;i++){
        if(separate(cross(n,a.edge(i)),a,b)||separate(cross(m,b.edge(i)),a,b))return false;
        for(int j=0;j<3;j++)if(separate(cross(a.edge(i),b.edge(j)),a,b))return false;
    }
    return true;
}
inline bool live(Face f){return f[0]!=f[1] && f[1]!=f[2] && f[0]!=f[2];}
inline bool has(Face f,Id v){return f[0]==v || f[1]==v || f[2]==v;}

class Index {
    struct Node {Bounds box; Id parent=0,left=0,right=0;};
    std::vector<Node> tree;
    std::vector<Id> leaf, order, head, next;
    std::vector<Bounds> boxes;
    std::vector<Face> faces;
    std::vector<Point> points;
    struct Edit {Id id; Face face; Bounds box;};
    std::vector<Edit> changes;
    Triangle triangle(Face f) const {return {points[f[0]],points[f[1]],points[f[2]]};}
    Id build(Id lo,Id hi,Id parent){
        Id slot=Id(tree.size());
        tree.emplace_back();
        Node& node=tree[slot];
        node.parent=parent;
        for(Id j=lo;j<hi;++j)node.box.merge(boxes[order[j]]);
        if(hi-lo<=4){
            node.right=hi;
            node.left=lo;
            for(Id j=lo;j<hi;++j)leaf[order[j]]=slot;
        }else{
            Point span=node.box.hi-node.box.lo;
            int k=span.y>span.x?1:0;
            if(span.z>span.axis(k))k=2;
            auto key=[&](Id i){return boxes[i].lo.axis(k)+boxes[i].hi.axis(k);};
            Id mid=(lo+hi)/2;
            std::nth_element(order.begin()+lo,order.begin()+mid,order.begin()+hi,
                             [&](Id a,Id b){return key(a)<key(b);});
            // Internal nodes have left > right. Leaves store [lo,hi).
            node.right=build(lo,mid,slot);
            node.left=build(mid,hi,slot);
        }
        return slot;
    }
    void refit(Id id){
        Id at=leaf[id];
        do{
            Node& n=tree[at];
            n.box=Bounds{};
            if(n.left<n.right){
                for(Id j=n.left;j<n.right;++j)n.box.merge(boxes[order[j]]);
            }else{
                n.box.merge(tree[n.left].box);
                n.box.merge(tree[n.right].box);
            }
            if(!at)break;
            at=n.parent;
        }while(true);
    }
    bool conflict(Id at,const Edit& edit,Id src,const Triangle& t) const {
        const Node& n=tree[at];
        if(!edit.box.meets(n.box))return false;
        if(n.left>n.right)return conflict(n.right,edit,src,t)||conflict(n.left,edit,src,t);
        for(Id i=n.left;i<n.right;++i){
            Id k=order[i];
            Face f=faces[k];
            if(has(f,src)||!live(f)||!edit.box.meets(boxes[k]))continue;
            int shared=has(f,edit.face[0])+has(f,edit.face[1])+has(f,edit.face[2]);
            if(shared==3 || (!shared && overlaps(t,triangle(f))))return true;
        }
        return false;
    }
public:
    // Rebuild incident lists each round. meshoptimizer locks both endpoints
    // of an accepted collapse for that round, so no target becomes a source.
    template<class V> void reset(const Id* idx,size_t count,const Id* remap,const V* xyz,size_t nv){
        points.resize(nv); head.assign(nv,~0u); next.resize(count);
        for(size_t i=0;i<nv;++i)points[i]={xyz[i].x,xyz[i].y,xyz[i].z};
        Id n=Id(count/3);
        faces.resize(n); boxes.resize(n); leaf.resize(n); order.resize(n);
        for(Id i=0;i<n;++i){
            for(Id j=3*i;j<3*i+3;++j){
                Id v=remap[idx[j]];
                faces[i][j%3]=v;
                next[j]=head[v]; head[v]=j;
            }
            boxes[i]=triangle(faces[i]).bounds();order[i]=i;
        }
        tree.clear();tree.reserve(2ull*n);
        if(n)build(0,n,0);
    }
    bool propose(Id src,Id dst,Point target,bool acceptConflict=false){
        changes.clear();
        const Point saved=points[src];
        if(src==dst)points[src]=target;
        for(Id j=head[src];j!=~0u;j=next[j]){
            Id id=j/3;
            Face f=faces[id];
            if(!live(f))continue;
            for(auto& v:f)if(v==src)v=dst;
            Edit e{id,f,{}};
            if(live(f)){
                Triangle t=triangle(f);
                e.box=t.bounds();
                if(!acceptConflict && conflict(0,e,src,t)){
                    points[src]=saved;
                    return false;
                }
            }
            changes.push_back(e);
        }
        for(const auto& e:changes){
            faces[e.id]=e.face; boxes[e.id]=e.box; refit(e.id);
        }
        return true;
    }
};
}
