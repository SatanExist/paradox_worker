// Visibility of face centres for the static game path. The Python caller
// supplies the same directions, double-precision mesh and span as _rays_seen.
#include <embree4/rtcore.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <limits>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {
template<class T> struct Vec {
    T x,y,z;
    Vec operator+(Vec p) const { return {x+p.x,y+p.y,z+p.z}; }
    Vec operator-(Vec p) const { return {x-p.x,y-p.y,z-p.z}; }
    Vec operator*(T k) const { return {x*k,y*k,z*k}; }
    Vec operator/(T k) const { return {x/k,y/k,z/k}; }
    T dot(Vec p) const { return x*p.x+y*p.y+z*p.z; }
    T length() const { return std::sqrt(dot(*this)); }
    Vec cross(Vec p) const { return {y*p.z-z*p.y,z*p.x-x*p.z,x*p.y-y*p.x}; }
};
using D = Vec<double>;
using F = Vec<float>;
F single(D p) { return {float(p.x),float(p.y),float(p.z)}; }

struct Scene {
    RTCDevice device = nullptr;
    RTCScene scene = nullptr;
    RTCGeometry mesh = nullptr;
    ~Scene() {
        if (mesh) rtcReleaseGeometry(mesh);
        if (scene) rtcReleaseScene(scene);
        if (device) rtcReleaseDevice(device);
    }
    void build(const double* v, size_t nv, const int64_t* f, size_t nf, int threads, bool compact) {
        device = rtcNewDevice(("threads="+std::to_string(threads)).c_str());
        if (!device) throw std::runtime_error("Embree initialization failed");
        scene = rtcNewScene(device);
        mesh = rtcNewGeometry(device,RTC_GEOMETRY_TYPE_TRIANGLE);
        if (!scene || !mesh) throw std::runtime_error("Embree scene allocation failed");
        auto flags = RTC_SCENE_FLAG_ROBUST;
        if (compact) flags = RTCSceneFlags(flags | RTC_SCENE_FLAG_COMPACT);
        rtcSetSceneFlags(scene,flags);
        auto* vertices = static_cast<float*>(rtcSetNewGeometryBuffer(
            mesh,RTC_BUFFER_TYPE_VERTEX,0,RTC_FORMAT_FLOAT3,4*sizeof(float),nv));
        auto* indices = static_cast<uint32_t*>(rtcSetNewGeometryBuffer(
            mesh,RTC_BUFFER_TYPE_INDEX,0,RTC_FORMAT_UINT3,3*sizeof(uint32_t),nf));
        if (!vertices || !indices) throw std::runtime_error("Embree buffer allocation failed");
        for (size_t i=0;i<nv;++i) {
            for (int k=0;k<3;++k) {
                float val = float(v[3*i+k]);
                if (!std::isfinite(val)) throw std::runtime_error("invalid vertex");
                vertices[4*i+k] = val;
            }
        }
        for (size_t i=0;i<3*nf;++i) {
            if (f[i]<0 || size_t(f[i])>=nv) throw std::runtime_error("invalid face index");
            indices[i] = uint32_t(f[i]);
        }
        rtcCommitGeometry(mesh);
        rtcAttachGeometry(scene,mesh);
        rtcCommitScene(scene);
        if (rtcGetDeviceError(device)!=RTC_ERROR_NONE || rtcGetSceneFlags(scene)!=flags)
            throw std::runtime_error("Embree build failed or unexpected scene flags");
    }
};

// Match libigl line_mesh_intersection: for each half-line test its axis
// and four parallel samples on a radius of 1e-5 model units. These offsets
// are independent of face position, so compute them once per direction.
constexpr double originBias = 1e-5;
struct Beam {
    F axis;
    std::array<F,5> offsets{};
    explicit Beam(D direction):axis(single(direction)) {
        constexpr float radius = 1e-5f;
        F radial = axis.cross({0,1,0});
        if (radial.length()<radius) radial = axis.cross({1,0,0});
        radial = radial/radial.length();
        // Float angle-axis rotation around the cast direction by a quarter turn.
        const float angle = float(2*3.14159265358979/4);
        const float c = std::cos(angle);
        const F a = axis*(1-c), b = axis*std::sin(angle);
        const F x{a.x*axis.x+c,a.x*axis.y-b.z,a.x*axis.z+b.y};
        const F y{a.x*axis.y+b.z,a.y*axis.y+c,a.y*axis.z-b.x};
        const F z{a.x*axis.z-b.y,a.y*axis.z+b.x,a.z*axis.z+c};
        for (size_t i=1;i<offsets.size();++i) {
            offsets[i] = radial*radius;
            radial = {x.dot(radial),y.dot(radial),z.dot(radial)};
        }
    }
    void nearest(RTCScene scene, F origin, RTCRayHit& best) const {
        for (F offset: offsets) {
            F p = origin+offset;
            RTCRayHit ray{};
            ray.ray = {p.x,p.y,p.z,0,axis.x,axis.y,axis.z,0,best.ray.tfar,~0u,0,0};
            ray.hit.geomID = RTC_INVALID_GEOMETRY_ID;
            rtcIntersect1(scene,&ray);
            if (ray.hit.geomID!=RTC_INVALID_GEOMETRY_ID && ray.ray.tfar<best.ray.tfar)
                best = ray;
        }
    }
};
struct View {
    D direction;
    Beam outward,inward;
    explicit View(D d):direction(d),outward(d),inward(d*(-1)) {}
    RTCHit cast(RTCScene scene,D centre,double span) const {
        D start = centre+direction*2*span;
        RTCRayHit best{};
        best.hit.geomID = RTC_INVALID_GEOMETRY_ID;
        best.ray.tfar = std::numeric_limits<float>::infinity();
        outward.nearest(scene,single(start-direction*originBias),best);
        inward.nearest(scene,single(start+direction*originBias),best);
        return best.hit;
    }
};

struct Surface {
    const double* vertices;
    const int64_t* faces;
    double span;
    D vertex(size_t face,int k) const {
        const double* p = vertices+3*faces[3*face+k];
        return {p[0],p[1],p[2]};
    }
    bool visible(RTCScene scene,size_t i,const std::vector<View>& views) const {
        D a=vertex(i,0),b=vertex(i,1),c=vertex(i,2);
        D centre=(a+b+c)/3;
        D n=(b-a).cross(c-a);
        double length=n.length();
        if (length==0) return true;
        n=n/std::max(length,1e-30);
        for (const View& view: views) {
            if (n.dot(view.direction)<=0.02) continue;
            RTCHit h=view.cast(scene,centre,span);
            if (h.geomID==RTC_INVALID_GEOMETRY_ID) continue;
            if (h.primID==i) return true;
            // Another triangle at the same position also counts as visible.
            D point=vertex(h.primID,0)*(1.-h.u-h.v)+vertex(h.primID,1)*h.u+vertex(h.primID,2)*h.v;
            if ((point-centre).length()<span*1e-5) return true;
        }
        return false;
    }
};
} // namespace

// Called through ctypes.CDLL. The caller retains all arrays until the threads join.
extern "C" int seen_faces(const double* vertices, size_t nv, const int64_t* faces, size_t nf,
                          const double* directions, size_t count, double span, int threads,
                          bool compact, uint8_t* output, char* error, size_t capacity) noexcept {
    try {
        if (!vertices || !faces || !directions || !output || !nv || !nf || !count ||
            nv>=UINT32_MAX || nf>=UINT32_MAX || threads<1 || !std::isfinite(span) || span<0)
            throw std::runtime_error("invalid visibility input");
        std::vector<View> views;
        for (size_t i=0;i<count;++i) {
            D d{directions[3*i],directions[3*i+1],directions[3*i+2]};
            if (!(d.length()>0)) throw std::runtime_error("invalid view direction");
            views.emplace_back(d);
        }
        Scene scene;
        scene.build(vertices,nv,faces,nf,threads,compact);
        Surface surface{vertices,faces,span};
        // One owner per output byte. The first successful direction ends that
        // face's search, without allocating per-direction arrays of rays.
        constexpr size_t block=256;
        std::atomic<size_t> next{0};
        std::atomic<bool> failed{false};
        auto work=[&] {
            for (;;) {
                size_t first=next.fetch_add(block,std::memory_order_relaxed);
                if (first>=nf) break;
                for (size_t i=first;i<std::min(nf,first+block);++i)
                    output[i]=surface.visible(scene.scene,i,views);
            }
            if (rtcGetDeviceError(scene.device)!=RTC_ERROR_NONE) failed=true;
        };
        {
            std::vector<std::jthread> pool;
            for (int i=1;i<threads;++i) pool.emplace_back(work);
            work();
        }
        if (failed) throw std::runtime_error("Embree visibility query failed");
        return 0;
    } catch (const std::exception& e) {
        std::snprintf(error,capacity,"%s",e.what());
        return -1;
    }
}
