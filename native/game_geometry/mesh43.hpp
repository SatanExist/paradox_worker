#pragma once
#include <algorithm>
#include <array>
#include <cassert>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <fstream>
#include <iostream>
#include <limits>
#include <vector>

using Clock = std::chrono::steady_clock;
using std::vector;
using Face = std::array<int,3>;
struct Point {
    double x,y,z;
    Point operator-(Point b) const {return {x-b.x,y-b.y,z-b.z};}
    Point operator+(Point b) const {return {x+b.x,y+b.y,z+b.z};}
    Point operator*(double s) const {return {x*s,y*s,z*s};}
    double dot(Point b) const {return x*b.x+y*b.y+z*b.z;}
};
inline Point cross(Point a,Point b){
    return {a.y*b.z-a.z*b.y,a.z*b.x-a.x*b.z,a.x*b.y-a.y*b.x};
}
inline Point unit(Point a){return a*(1/std::sqrt(a.dot(a)));}
inline Point rounded(Point a){return {float(a.x),float(a.y),float(a.z)};}
struct Camera {
    Point right,up,normal,center;
    double scale,offset;
    Point screen(Point x) const {
        Point v=(x-center)*scale;
        return {v.dot(right)+offset,v.dot(up)+offset,v.dot(normal)};
    }
    Point world(Point p) const {
        return center+(right*(p.x-offset)+up*(p.y-offset)+normal*p.z)*(1/scale);
    }
};
struct Op {int keep,drop,deleted[2]; Point p;};
static_assert(sizeof(Op)==40);
using Tri = std::array<Point,3>;
struct Patch {
    vector<int> ids;
    vector<Tri> before,after;
    Point lo,hi;
    void include(Point p){
        lo={std::min(lo.x,p.x),std::min(lo.y,p.y),std::min(lo.z,p.z)};
        hi={std::max(hi.x,p.x),std::max(hi.y,p.y),std::max(hi.z,p.z)};
    }
};

// Replay only. This class never decides which contraction is allowed.
struct Mesh {
    vector<Point> x;
    vector<Face> f;
    vector<vector<int>> star;
    vector<Op> ops;
    Point center;
    double span;
    Patch patch;
    Mesh(){
        std::ifstream src("input.bin",std::ios::binary);
        int h[3];src.read((char*)h,sizeof h);
        assert(src && h[0]>0 && h[1]>0 && h[2]==20000);
        x.resize(h[0]);f.resize(h[1]);star.resize(x.size());
        for(int k=0;k<3;++k)for(auto& v:x){
            double t;src.read((char*)&t,8);
            (k==0?v.x:k==1?v.y:v.z)=float(t);
        }
        for(int k=0;k<3;++k)for(auto& t:f)src.read((char*)&t[k],4);
        assert(src);
        patch.lo=patch.hi=x.front();
        for(Point p:x)patch.include(p);
        center=(patch.lo+patch.hi)*.5;
        auto d=patch.hi-patch.lo;
        span=std::max({d.x,d.y,d.z});
        for(int i=0;i<int(f.size());++i)for(int v:f[i])star.at(v).push_back(i);
        std::ifstream log("events.bin",std::ios::binary|std::ios::ate);
        assert(log && log.tellg()>0 && size_t(log.tellg())%sizeof(Op)==0);
        ops.resize(size_t(log.tellg())/sizeof(Op));
        log.seekg(0);log.read((char*)ops.data(),ops.size()*sizeof(Op));
        assert(log);
    }
    Camera camera(Point n,int resolution,int side) const {
        n=unit(n);
        Point r=unit(cross(std::abs(n.y)<.9?Point{0,1,0}:Point{0,0,-1},n));
        return {r,cross(n,r),n,center,resolution/span,(side-1)*.5};
    }
    Tri triangle(int id) const {
        const auto& t=f[id];return {x[t[0]],x[t[1]],x[t[2]]};
    }
    const Patch& propose(const Op& op){
        auto& p=patch;
        p.lo=p.hi=rounded(op.p);
        p.ids.clear();p.before.clear();p.after.clear();
        for(int v:{op.keep,op.drop})for(int id:star.at(v)){
            auto t=f[id];
            if(t[0]<0 || (v==op.drop && std::find(t.begin(),t.end(),op.keep)!=t.end()))continue;
            p.ids.push_back(id);
            Tri tri=triangle(id);
            p.before.push_back(tri);
            for(Point vtx:tri)p.include(vtx);
            if(id==op.deleted[0] || id==op.deleted[1])continue;
            for(int j=0;j<3;++j)if(t[j]==op.keep || t[j]==op.drop)tri[j]=rounded(op.p);
            p.after.push_back(tri);
        }
        return p;
    }
    void apply(const Op& op){
        x[op.keep]=rounded(op.p);
        auto& list=star[op.keep];
        list.clear();
        for(int id:patch.ids){
            if(id==op.deleted[0] || id==op.deleted[1]){f[id][0]=-1;continue;}
            for(int& i:f[id])if(i==op.drop)i=op.keep;
            list.push_back(id);
        }
        star[op.drop].clear();
    }
    void dump() const {
        std::ofstream out("end.bin",std::ios::binary);
        for(auto t:f)if(t[0]>=0)for(int i:t)out.write((const char*)&x[i],sizeof(Point));
        assert(out);
    }
};
inline int sample(int j,size_t n){return int((j*n+99)/100);}
