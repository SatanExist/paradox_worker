// Sparse rays. The detector sees coordinates and a local proposal, no event or asset IDs.
#pragma once
#include "mesh43.hpp"
#include <span>

namespace local {
constexpr int grid=1024, tile=16, size=1792, tiles=size/tile;
constexpr float background=-1e30f;
struct Probe {float x,y,limit; int count;};
struct Alert {Point point; int view; bool pit;};
struct View {
    Camera cam;
    vector<int> start;
    vector<Probe> probes;
    explicit View(Camera c):cam(c){}
};
struct Hit {
    double depth;
    int count;
};
struct Prepared {
    Point a,u,v;
    double det;
    explicit Prepared(const Tri& t):
        a(t[0]),u(t[1]-a),v(t[2]-a),det(u.x*v.y-v.x*u.y){}
    double depth(double x,double y)const{
        if(det==0)return background;
        const double s=((x-a.x)*v.y-(y-a.y)*v.x)/det;
        if(s<0 || s>1)return background;
        const double t=((y-a.y)*u.x-(x-a.x)*u.y)/det;
        if(t<0 || s+t>1)return background;
        return a.z+u.z*s+v.z*t;
    }
};
inline Tri project(const Camera& c,const Tri& t){
    return {c.screen(t[0]),c.screen(t[1]),c.screen(t[2])};
}
inline void raster(vector<float>& image,const Tri& t){
    const auto& [a,b,c]=t;
    Prepared tri(t);
    const int l=int(std::ceil(std::min({a.x,b.x,c.x}))),r=int(std::floor(std::max({a.x,b.x,c.x})));
    const int bot=int(std::ceil(std::min({a.y,b.y,c.y}))),top=int(std::floor(std::max({a.y,b.y,c.y})));
    assert(l>=0 && bot>=0 && r<size && top<size);
    for(int y=bot;y<=top;++y)for(int x=l;x<=r;++x){
        auto& current=image[y*size+x];
        current=std::max(current,float(tri.depth(x,y)));
    }
}

// Opposite neighbours cancel first-order tilt. Require three of four axes
// and ignore abrupt layer changes beyond twice the sampling radius.
inline float pitHeight(const vector<float>& image,int i){
    float z=image[i],best=0;
    for(int r:{3,6,12}){
        float first=1e9f,second=1e9f;
        for(int d:{r,r*size,r*(size+1),r*(size-1)}){
            float a=image[i+d]-z,b=image[i-d]-z;
            float depth=(std::abs(a)>2*r || std::abs(b)>2*r)?0:(a+b)*.5f;
            if(depth<first){second=first;first=depth;}
            else if(depth<second)second=depth;
        }
        best=std::max(second,best);
    }
    return best;
}
inline bool gap(const vector<float>& image,int i){
    bool nearSurface=false;
    for(int d:{1,size,size+1,size-1}){
        if(image[i-d]!=background || image[i+d]!=background)return false;
        for(int r:{3,6,12})nearSurface|=image[i-r*d]!=background || image[i+r*d]!=background;
    }
    return nearSurface;
}

class Detector {
    vector<View> views;
    vector<Prepared> oldFaces,newFaces;
    static Hit query(const vector<Prepared>& faces,const Probe& p){
        Hit h{background,0};
        for(const auto& t:faces){
            double z=t.depth(p.x,p.y);
            if(z>p.limit){++h.count;h.depth=std::max(h.depth,z);}
        }
        return h;
    }
public:
    vector<Alert> alerts;
    int visited=0;
    void add(Camera camera,std::span<const Point> x,std::span<const Face> faces){
        views.emplace_back(camera);
        View& v=views.back();
        vector<float> image(size*size,background);
        for(auto f:faces)raster(image,project(camera,{x[f[0]],x[f[1]],x[f[2]]}));
        for(int ty=0;ty<tiles;++ty)for(int tx=0;tx<tiles;++tx){
            v.start.push_back(int(v.probes.size()));
            for(int y=ty*tile;y<(ty+1)*tile;y+=2)for(int u=tx*tile;u<(tx+1)*tile;u+=2){
                if(y<12 || u<12 || y>=size-12 || u>=size-12)continue;
                int i=y*size+u;
                float z=image[i];
                if(z==background){
                    if(gap(image,i))v.probes.push_back({float(u),float(y),background,0});
                }else{
                    float height=pitHeight(image,i);
                    if(height>=1)v.probes.push_back({float(u),float(y),z+.5f*height,0});
                }
            }
        }
        v.start.push_back(int(v.probes.size()));
    }
    size_t bytes()const{
        size_t b=views.capacity()*sizeof(View)+alerts.capacity()*sizeof(Alert)
                +(oldFaces.capacity()+newFaces.capacity())*sizeof(Prepared);
        for(const View& v:views)b+=v.probes.capacity()*sizeof(Probe)+v.start.capacity()*sizeof(int);
        return b;
    }
    size_t count()const{
        size_t n=0;
        for(const View& v:views)n+=v.probes.size();
        return n;
    }
    // Historical replay always commits, even if the detector would object.
    // The change in number of occluders includes all old and new local faces.
    void check(const Patch& p){
        alerts.clear();visited=0;
        Point mid=(p.hi+p.lo)*.5,half=(p.hi-p.lo)*.5;
        auto extent=[&](Point a){
            return std::abs(a.x)*half.x+std::abs(a.y)*half.y+std::abs(a.z)*half.z;
        };
        for(int k=0;k<int(views.size());++k){
            auto& view=views[k];
            const Camera& c=view.cam;
            Point m=c.screen(mid);
            // Conservative projection of the 3D patch box, padded for roundoff.
            double rx=extent(c.right)*c.scale+1e-6,ry=extent(c.up)*c.scale+1e-6;
            int x0=std::max(0,int((m.x-rx)/tile)),x1=std::min(tiles-1,int((m.x+rx)/tile));
            int y0=std::max(0,int((m.y-ry)/tile)),y1=std::min(tiles-1,int((m.y+ry)/tile));
            if(x1<x0)continue;
            double front=m.z+extent(c.normal)*c.scale+1e-6;
            bool prepared=false;
            int gaps=0;
            size_t first=alerts.size();
            for(int y=y0;y<=y1;++y){
                const int end=view.start[y*tiles+x1+1];
                for(int j=view.start[y*tiles+x0];j<end;++j){
                    auto& q=view.probes[j];
                    if(q.limit>front || std::abs(q.x-m.x)>rx || std::abs(q.y-m.y)>ry)continue;
                    if(!prepared){
                        oldFaces.clear();newFaces.clear();
                        for(auto& t:p.before)oldFaces.emplace_back(project(c,t));
                        for(auto& t:p.after)newFaces.emplace_back(project(c,t));
                        prepared=true;
                    }
                    ++visited;
                    Hit a=query(oldFaces,q),b=query(newFaces,q);
                    int n=q.count+b.count-a.count;
                    assert(q.count>=a.count && n>=0);
                    if(!q.count && n>0){
                        bool pit=q.limit!=background;
                        alerts.push_back({c.world({q.x,q.y,b.depth}),k,pit});
                        gaps+=!pit;
                    }
                    q.count=n;
                }
            }
            if(gaps==1){
                auto it=std::find_if(alerts.begin()+first,alerts.end(),[](auto& a){return !a.pit;});
                alerts.erase(it);
            }
        }
    }
};
}
