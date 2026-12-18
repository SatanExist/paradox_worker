// Static colour bake only. Node owns all typed arrays until this synchronous
// call returns. Only the calling thread uses Node-API.
#include <node_api.h>
#include <embree4/rtcore.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <numbers>
#include <span>
#include <stdexcept>
#include <string>
#include <thread>
#include <type_traits>
#include <vector>

namespace {
using namespace std;
using Bytes = span<uint8_t>;
using Floats = span<float>;
constexpr int sub = 2, rays = 32, per = rays/(sub*sub), stride = 15;
constexpr double tilt = 0.8660254037844387; // cos(pi/6)
void check(bool ok, const char* msg) {
    if (!ok) throw runtime_error(msg);
}
struct Value {
    napi_env env;
    napi_value v;
    Value operator[](const char* key) const {
        napi_value out;
        check(napi_get_named_property(env,v,key,&out)==napi_ok,key);
        return {env,out};
    }
    Value element(uint32_t i) const {
        napi_value out;
        check(napi_get_element(env,v,i,&out)==napi_ok,"array element");
        return {env,out};
    }
    bool absent() const {
        napi_valuetype t;
        check(napi_typeof(env,v,&t)==napi_ok,"type");
        return t==napi_null || t==napi_undefined;
    }
    double number() const {
        double d;
        check(napi_get_value_double(env,v,&d)==napi_ok && isfinite(d),"invalid bake parameter");
        return d;
    }
    int integer(int max) const {
        double d=number();
        check(d>=1 && d<=max && floor(d)==d,"invalid dimension or thread count");
        return int(d);
    }
    template<class T> span<T> array(size_t expected=0, bool optional=false) const {
        if(optional && absent()) return {};
        napi_typedarray_type type;
        void* data;
        size_t n;
        constexpr auto want = is_same_v<T,float> ? napi_float32_array :
            is_same_v<T,uint32_t> ? napi_uint32_array : is_same_v<T,int32_t> ? napi_int32_array :
            is_same_v<T,uint16_t> ? napi_uint16_array : napi_uint8_array;
        check(napi_get_typedarray_info(env,v,&type,&n,&data,nullptr,nullptr)==napi_ok &&
              type==want && data && n && (!expected || n==expected),"invalid bake buffer");
        return {static_cast<T*>(data),n};
    }
};

struct Vec {
    double x,y,z;
    Vec operator+(Vec b) const { return {x+b.x,y+b.y,z+b.z}; }
    Vec operator-(Vec b) const { return {x-b.x,y-b.y,z-b.z}; }
    Vec operator*(double s) const { return {x*s,y*s,z*s}; }
    Vec mul(Vec b) const { return {x*b.x,y*b.y,z*b.z}; }
    double dot(Vec b) const { return x*b.x+y*b.y+z*b.z; }
    Vec cross(Vec b) const { return {y*b.z-z*b.y,z*b.x-x*b.z,x*b.y-y*b.x}; }
    Vec unit() const {
        double len=sqrt(dot(*this));
        return len ? Vec{x/len,y/len,z/len} : Vec{};
    }
};
Vec vec(const float* a) { return {a[0],a[1],a[2]}; }
Vec rgb(Value v) { return {v.element(0).number(),v.element(1).number(),v.element(2).number()}; }
uint8_t byte(double x) { return uint8_t(255*clamp(x,0.,1.)+0.5); }
uint8_t gammaByte(double v) {
    return byte(v<=0.0031308 ? 12.92*v : 1.055*pow(min(1.,v),1./2.4)-0.055);
}
struct Texture {
    Bytes buf;
    int w,h,s,t;
    explicit Texture(Value v,int channels=3) {
        if(v.absent()) return;
        w=v["w"].integer(1<<20); h=v["h"].integer(1<<20);
        s=v["wrapS"].integer(65535); t=v["wrapT"].integer(65535);
        buf=v["data"].array<uint8_t>(size_t(w)*h*channels);
    }
    explicit operator bool() const { return !buf.empty(); }
    static int at(double x,int n,int wrap) {
        if(wrap==33071) return int(clamp(x,0.,double(n-1)));
        int period=wrap==10497 ? n : 2*n;
        int i=int(fmod(x,period));
        if(i<0) i+=period;
        return i<n ? i : 2*n-1-i;
    }
    template<class Sample> Vec bilinear(double u,double v,Sample get) const {
        double x=u*w-.5,y=v*h-.5, x0=floor(x),y0=floor(y);
        double fx=x-x0,fy=y-y0;
        int a=at(x0,w,s),b=at(x0+1,w,s),c=at(y0,h,t),d=at(y0+1,h,t);
        return get(a,c)*((1-fx)*(1-fy)/255)+get(b,c)*(fx*(1-fy)/255)+
               get(a,d)*((1-fx)*fy/255)+get(b,d)*(fx*fy/255);
    }
    Vec read(double u,double v) const {
        auto get=[&](int i,int j)->Vec {
            const auto* p=buf.data()+3*(size_t(j)*w+i);
            return {double(p[0]),double(p[1]),double(p[2])};
        };
        return bilinear(u,v,get);
    }
    // Filter in linear light with coverage. Convert back to straight RGB only
    // after combining all subsamples, so transparent black cannot darken edges.
    template<class Linear> Vec rgba(double u,double v,double& alpha,Linear linear) const {
        auto pixel=[&](int i,int j) {return buf.data()+4*(size_t(j)*w+i);};
        alpha=bilinear(u,v,[&](int i,int j) {return Vec{double(pixel(i,j)[3]),0,0};}).x;
        return bilinear(u,v,[&](int i,int j) {
            auto p=pixel(i,j);
            return linear(Vec{p[0]/255.,p[1]/255.,p[2]/255.})*p[3];
        });
    }
};
struct Material {
    Vec base,glow;
    double rough,metal,scale;
    Texture colour,mr,normal,emission;
    explicit Material(Value m,int channels):base(rgb(m["factor"])),glow(rgb(m["glow"])),
        rough(m["rough"].number()),metal(m["metal"].number()),scale(m["normalScale"].number()),
        colour(m["base"],channels),mr(m["mr"]),normal(m["normal"]),emission(m["glowMap"]) {}
};
struct Hit {
    uint32_t f;
    size_t i,j,k;
    double a,b,c;
    Vec mix(Floats ar) const {
        return vec(&ar[3*i])*a+vec(&ar[3*j])*b+vec(&ar[3*k])*c;
    }
    Vec smooth;
    double u,v;
};
struct Counts {
    uint64_t missed=0,missedLeft=0,behind=0,behindLeft=0,steep=0,rays=0,aoRays=0;
};
struct Scene {
    RTCDevice device=nullptr;
    RTCScene scene=nullptr;
    RTCGeometry mesh=nullptr;
    ~Scene() {
        if(mesh) rtcReleaseGeometry(mesh);
        if(scene) rtcReleaseScene(scene);
        if(device) rtcReleaseDevice(device);
    }
    void build(Floats pos,span<uint32_t> idx,int threads) {
        device=rtcNewDevice(("threads="+to_string(threads)).c_str());
        check(device,"Embree device creation failed");
        scene=rtcNewScene(device);
        mesh=rtcNewGeometry(device,RTC_GEOMETRY_TYPE_TRIANGLE);
        check(scene && mesh,"Embree scene creation failed");
        rtcSetSceneFlags(scene,RTC_SCENE_FLAG_ROBUST);
        // Embree requires a readable fourth float after the last float3.
        auto* vertices=rtcSetNewGeometryBuffer(mesh,RTC_BUFFER_TYPE_VERTEX,0,RTC_FORMAT_FLOAT3,12,pos.size()/3);
        check(vertices,"Embree vertex allocation failed");
        memcpy(vertices,pos.data(),pos.size_bytes());
        rtcSetSharedGeometryBuffer(mesh,RTC_BUFFER_TYPE_INDEX,0,RTC_FORMAT_UINT3,idx.data(),0,12,idx.size()/3);
        rtcCommitGeometry(mesh);
        rtcAttachGeometry(scene,mesh);
        rtcCommitScene(scene);
        check(rtcGetDeviceError(device)==RTC_ERROR_NONE,"Embree BVH build failed");
    }
    bool trace(Vec o,Vec d,double far,RTCRayHit& h) const {
        h.ray={float(o.x),float(o.y),float(o.z),0,float(d.x),float(d.y),float(d.z),0,
               float(far),~0u,0,0};
        h.hit.geomID=RTC_INVALID_GEOMETRY_ID;
        rtcIntersect1(scene,&h);
        return h.hit.geomID!=RTC_INVALID_GEOMETRY_ID;
    }
};

struct Baker {
    Scene scene;
    int size,threads;
    double reach,far,aoFar;
    bool backs,normalOnly=false;
    Floats pos,nor,uv,tang,colour,opacity,light;
    bool rgba;
    span<uint32_t> idx;
    span<uint16_t> owner;
    span<int32_t> tri;
    Bytes inside,valid,normal,base,mr,emission,ao;
    vector<Material> mats;
    array<float,4097> lut;
    array<double,rays> hammer{};

    explicit Baker(Value job) {
        size=job["size"].integer(4096);
        threads=job["threads"].integer(16);
        reach=job["reach"].number(); far=job["far"].number(); aoFar=job["aoFar"].number();
        auto mode=job["normalOnly"];
        check(mode.absent() || napi_get_value_bool(job.env,mode.v,&normalOnly)==napi_ok,"invalid normal mode");
        check(reach>0 && (normalOnly ? aoFar==0 : aoFar>0) && napi_get_value_bool(job.env,job["backs"].v,&backs)==napi_ok,"invalid ray settings");
        pos=job["pos"].array<float>(); idx=job["index"].array<uint32_t>();
        size_t nv=pos.size()/3;
        light=job["light"].array<float>();
        check(pos.size()%3==0 && idx.size()%3==0 && light.size()%(3*stride)==0,"invalid triangle data");
        for(auto i:idx) check(i<nv,"invalid vertex index");
        nor=job["nor"].array<float>(3*nv,true);
        uv=job["uvs"].array<float>(2*nv,true);
        tang=job["tang"].array<float>(4*idx.size(),true);
        colour=job["colours"].array<float>(3*nv,true);
        owner=job["owner"].array<uint16_t>(nv,true);
        size_t pixels=size*size;
        base=job["maps"]["baseColor"].array<uint8_t>(0,normalOnly);
        rgba=base.size()==4*pixels;
        check(normalOnly ? base.empty() : (rgba || base.size()==3*pixels),"invalid albedo buffer");
        opacity=job["opacity"].array<float>(nv,true);
        Value materials=job["mats"];
        int count=materials["length"].integer(65536);
        for(int i=0;i<count;++i) mats.emplace_back(materials.element(i),rgba?4:3);
        for(auto i:owner) check(i<count,"invalid material");
        tri=job["tri"].array<int32_t>(sub*sub*pixels);
        for(auto f:tri) check(size_t(f)<=light.size()/(3*stride),"invalid UV triangle");
        inside=job["inside"].array<uint8_t>(pixels);
        Value maps=job["maps"];
        valid=maps["valid"].array<uint8_t>(pixels);
        normal=maps["normal"].array<uint8_t>(3*pixels);
        mr=maps["metallicRoughness"].array<uint8_t>(3*pixels,normalOnly);
        ao=maps["occlusion"].array<uint8_t>(3*pixels,normalOnly);
        emission=maps["emissive"].array<uint8_t>(3*pixels,true);
        for(const auto& m:mats) if(m.emission) {
            check(!uv.empty(),"missing emission UVs");
            if(m.glow.x>0 || m.glow.y>0 || m.glow.z>0)
                check(!emission.empty(),"missing emission output");
        }
        for(auto buf:{light,pos,nor,uv,tang,colour,opacity})
            for(float v:buf) check(isfinite(v),"non-finite bake input");
        for(size_t i=0;i<lut.size();i++) {
            double x=i/4096.;
            lut[i]=float(x<=0.04045 ? x/12.92 : pow((x+.055)/1.055,2.4));
        }
        for(int j=0;j<rays;++j)
            for(int k=j,b=1;k;k>>=1,++b) hammer[j]+=(k&1)/double(1<<b);
        scene.build(pos,idx,threads);
    }
    const Material& material(const Hit& h) const { return mats[owner.empty()?0:owner[h.i]]; }
    Vec linear(Vec c) const {
        auto channel=[&](double v){return lut[int(clamp(v,0.,1.)*4096+.5)];};
        return {channel(c.x),channel(c.y),channel(c.z)};
    }

    // Use Embree for visibility, then recover the sample on the selected
    // triangle in double precision for texture lookup and the AO origin.
    bool cast(Vec p,Vec d,double out,Hit& h,Vec& n) const {
        Vec o=p+d*out, dir=d*(-1);
        RTCRayHit ray;
        if(!scene.trace(o,dir,out*2,ray)) return false;
        size_t f=ray.hit.primID;
        h.f=f; h.i=idx[3*f]; h.j=idx[3*f+1]; h.k=idx[3*f+2];
        Vec v=vec(&pos[h.i*3]), e1=vec(&pos[h.j*3])-v, e2=vec(&pos[h.k*3])-v;
        Vec face=e1.cross(e2);
        double denom=dir.dot(face);
        double dist=denom ? (v-o).dot(face)/denom : ray.ray.tfar;
        Vec w=o+dir*dist-v;
        double uu=e1.dot(e1),vv=e2.dot(e2),uv0=e1.dot(e2);
        double wu=w.dot(e1),wv=w.dot(e2),D=uu*vv-uv0*uv0;
        h.b=clamp(D ? (vv*wu-uv0*wv)/D : 0.,0.,1.);
        h.c=clamp(D ? (uu*wv-uv0*wu)/D : 0.,0.,1.-h.b);
        h.a=1-h.b-h.c;
        auto at=[&](int k) {return uv.empty()?0.:uv[2*h.i+k]*h.a+uv[2*h.j+k]*h.b+uv[2*h.k+k]*h.c;};
        h.u=at(0); h.v=at(1);
        n=nor.empty()?Vec{}:h.mix(nor);
        h.smooth=n=(n.dot(n)==0 ? face : n).unit();
        auto& m=material(h);
        if(m.normal && !tang.empty()) {
            Vec tex=m.normal.read(h.u,h.v)*2-Vec{1,1,1};
            const float* t=&tang[12*f];
            Vec tangent=vec(t)*h.a+vec(t+4)*h.b+vec(t+8)*h.c;
            Vec bitangent=n.cross(tangent)*(t[3]<0?-1:1);
            n=(tangent*(tex.x*m.scale)+bitangent*(tex.y*m.scale)+n*tex.z).unit();
        }
        return true;
    }

    static double rotation(uint32_t i) {
        uint32_t h=i^0x9e3779b9u;
        h=(h^(h>>16))*0x85ebca6bu;
        h=(h^(h>>13))*0xc2b2ae35u;
        return (h^(h>>16))/4294967296.;
    }
    double open(const Hit& h,Vec d,int sample,double turn) const {
        Vec g=h.smooth;
        if(g.dot(d)<0) g=g*(-1);
        Vec t{0,-1,0},b{-1,0,0};
        if(g.z>=-.9999999) {
            double a=1/(1+g.z), k=-g.x*g.y*a;
            t={1-g.x*g.x*a,k,-g.x}; b={k,1-g.y*g.y*a,-g.y};
        }
        Vec o=h.mix(pos)+g*(aoFar*1e-3);
        double shut=0;
        for(int j=sample*per;j<(sample+1)*per;++j) {
            double u=(j+.5)/rays, v=hammer[j]+turn;
            double angle=2*numbers::pi*(v-floor(v)), r=sqrt(u);
            Vec dir=t*(r*cos(angle))+b*(r*sin(angle))+g*sqrt(1-u);
            RTCRayHit ray;
            if(scene.trace(o,dir,aoFar,ray)) shut+=1-ray.ray.tfar/aoFar;
        }
        return per-shut;
    }

    void pixel(int x,int y,Counts& count) const {
        int pixel=y*size+x, fine=size*sub;
        double turn=rotation(pixel),rough=0,metal=0,visibility=0;
        Vec normals{},colours{},glow{};
        double coverage=0;
        int got=0;
        bool inner=inside[pixel], missed=false,behind=false,left=false,steep=false;
        for(int s=0;s<sub*sub;s++) {
            int sx=x*sub+s%sub, sy=y*sub+s/sub;
            int face=tri[sy*fine+sx]-1;
            if(face<0) continue;
            const float* l=light.data()+size_t(face)*3*stride;
            double u0=l[13], v0=l[14], u1=l[stride+13]-u0,v1=l[stride+14]-v0;
            double u2=l[2*stride+13]-u0,v2=l[2*stride+14]-v0;
            double u=(sx+.5)/fine-u0, v=(sy+.5)/fine-v0,det=u1*v2-u2*v1;
            double b=(u*v2-u2*v)/det, c=(u1*v-u*v1)/det, a=1-b-c;
            auto mix=[&](int k) {return vec(l+k)*a+vec(l+stride+k)*b+vec(l+2*stride+k)*c;};
            Vec p=mix(0),d=mix(3).unit(),n=mix(6),t=mix(9);
            Vec bit=n.cross(t)*(l[12]<0?-1:1),co=bit.cross(n);
            Vec tangent{};
            Hit h{};
            auto look=[&](double k) {
                ++count.rays;
                Vec heavy;
                if(!cast(p,d,k*reach,h,heavy)) return false;
                tangent=Vec{co.dot(heavy),n.cross(t).dot(heavy),t.cross(bit).dot(heavy)}.unit();
                if(t.dot(co)<0) tangent=tangent*(-1);
                return true;
            };
            bool met=look(1);
            if(met && backs && tangent.z<0) {
                behind=true;
                auto first=h;
                Vec original=tangent;
                if(look(3) && tangent.z>0) {
                    if(!inner) h=first; // keep colour and AO off neighbouring islands
                } else {
                    h=first; tangent=original; left=true;
                }
            } else if(!met && inner) {
                missed=true;
                for(double k=3;!met && (k==3 || k*.5*reach<far);k*=2) met=look(k);
            }
            if(!met) continue;
            if(tangent.z<tilt) {
                double q=sqrt(1-tilt*tilt)/max(1e-6,hypot(tangent.x,tangent.y));
                tangent={tangent.x*q,tangent.y*q,tilt};
                steep=true;
            }
            normals=normals+tangent;
            ++got;
            if(normalOnly) continue;
            visibility+=open(h,d,s,turn);
            count.aoRays+=per;
            auto& m=material(h);
            Vec albedo=m.base;
            if(rgba) {
                double alpha=1;
                if(m.colour)
                    albedo=albedo.mul(m.colour.rgba(h.u,h.v,alpha,[&](Vec v){return linear(v);}));
                if(!opacity.empty()) {
                    double a=opacity[h.i]*h.a+opacity[h.j]*h.b+opacity[h.k]*h.c;
                    albedo=albedo*a;
                    alpha*=a;
                }
                coverage+=alpha;
            } else if(m.colour) albedo=albedo.mul(linear(m.colour.read(h.u,h.v)));
            if(!colour.empty()) albedo=albedo.mul(h.mix(colour));
            colours=colours+albedo;
            Vec orm=m.mr?m.mr.read(h.u,h.v):Vec{1,1,1};
            rough+=m.rough*orm.y;
            metal+=m.metal*orm.z;
            if(!emission.empty())
                glow=glow+(m.emission?m.glow.mul(linear(m.emission.read(h.u,h.v))):m.glow);
        }
        count.missed+=missed; count.missedLeft+=missed && !got;
        count.behind+=behind; count.behindLeft+=left; count.steep+=steep;
        if(!got) return;
        int i=(size-1-y)*size+x;
        valid[i]=1;
        normal[3*i]=byte(normals.x/got*.5+.5);
        normal[3*i+1]=byte(normals.y/got*.5+.5);
        normal[3*i+2]=byte(normals.z/got*.5+.5);
        if(normalOnly) return;
        auto write=[&](Bytes out,Vec col) {
            out[3*i]=gammaByte(col.x/got);
            out[3*i+1]=gammaByte(col.y/got);
            out[3*i+2]=gammaByte(col.z/got);
        };
        if(rgba) {
            double divisor=coverage>0?coverage:1;
            base[4*i]=gammaByte(colours.x/divisor);
            base[4*i+1]=gammaByte(colours.y/divisor);
            base[4*i+2]=gammaByte(colours.z/divisor);
            base[4*i+3]=byte(coverage/got);
        } else write(base,colours);
        if(!emission.empty()) write(emission,glow);
        mr[3*i+1]=byte(rough/got);
        mr[3*i+2]=byte(metal/got);
        fill_n(ao.data()+3*i,3,byte(visibility/(got*per)));
    }
    vector<Counts> run() const {
        // Match bake.mjs: a worker owns a complete band of 16 rows.
        constexpr int band=16;
        atomic<int> next{0};
        vector<Counts> results(threads);
        vector<jthread> pool;
        for(int i=0;i<threads;i++) pool.emplace_back([&,i]{
            Counts local;
            for(int y=next.fetch_add(band);y<size;y=next.fetch_add(band))
                for(int row=y;row<min(y+band,size);++row)
                    for(int x=0;x<size;x++) pixel(x,row,local);
            results[i]=local;
        });
        pool.clear(); // join before returning or moving the counters
        check(rtcGetDeviceError(scene.device)==RTC_ERROR_NONE,"Embree trace failed");
        return results;
    }
};

napi_value bake(napi_env env,napi_callback_info info) {
    try {
        size_t argc=1;
        napi_value job,results;
        check(napi_get_cb_info(env,info,&argc,&job,nullptr,nullptr)==napi_ok && argc==1,"missing bake job");
        auto stats=Baker({env,job}).run();
        check(napi_create_array_with_length(env,stats.size(),&results)==napi_ok,"results");
        for(size_t i=0;i<stats.size();i++) {
            napi_value obj;
            check(napi_create_object(env,&obj)==napi_ok,"counters");
            auto put=[&](const char* key,uint64_t value) {
                napi_value n;
                check(napi_create_double(env,double(value),&n)==napi_ok &&
                      napi_set_named_property(env,obj,key,n)==napi_ok,key);
            };
            auto& c=stats[i];
            put("missed",c.missed); put("missedLeft",c.missedLeft);
            put("behind",c.behind); put("behindLeft",c.behindLeft);
            put("steep",c.steep); put("rays",c.rays); put("aoRays",c.aoRays);
            check(napi_set_element(env,results,i,obj)==napi_ok,"result");
        }
        return results;
    } catch(const exception& e) {
        napi_throw_error(env,nullptr,e.what());
        return nullptr;
    }
}
}
NAPI_MODULE_INIT() {
    (void)exports;
    napi_value fn;
    if(napi_create_function(env,"bake",NAPI_AUTO_LENGTH,bake,nullptr,&fn)!=napi_ok) return nullptr;
    return fn;
}
