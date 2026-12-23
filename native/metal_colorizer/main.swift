// Metal compute colorizer for Apple Silicon.
// Reads the same RVC1..6 / RVT1..6 / RVS1..6 job files as native/vulkan_colorizer and writes the
// same RGBA8 output, so raven_app/vulkan_engine.py can drive either backend.
// The three kernels are line-for-line ports of the GLSL compute shaders.
//
// Differences that do not change results:
//  - points, scores and output live in unified memory: no staging or readback copies;
//  - images are decoded concurrently ahead of the GPU;
//  - time-gated views dispatch only the contiguous range of points inside their window
//    when the cloud is stored in scan order (the kernels still test every point's time).
import Foundation
import Metal
import MetalKit

let shaderSource = """
#include <metal_stdlib>
using namespace metal;

struct Camera {
    float4x4 R_cw;
    float4 C_world;      // xyz optical centre, w view time
    float4 intr;         // fx fy cx cy
    float4 radial;       // k1 k2 k3 k4
    float4 prism;        // p1 p2 sx1 sy1
    int2 zsize;
    float2 zscale;
    float min_z;
    float max_radius;
    uint num_points;     // exclusive end index of this dispatch
    float time_window;
    float4 log_gain;
    float4 vignette;     // w: seconds over which a photo loses rank (RVS jobs)
    float4 ppisp_h[3];   // [1].w: rank of this photo, [2].w: 1 = rules for a moving scanner (RVS jobs)
    float4 grid[36];
    uint first_point;
    uint pad0; uint pad1; uint pad2;
    uint covered[24];    // RVS jobs: 32 x 24 cells over the photo, a word per row; bit set = something is in front of the scene
};

struct Resolve { uint num_points; float outlier_threshold; };

struct Projection { float u; float v; float d; float r_px; bool ok; };

static inline Projection project(constant Camera &cam, float4 point) {
    Projection out; out.ok = false; out.u = 0; out.v = 0; out.d = 0; out.r_px = 0;
    if (cam.time_window > 0.0f && fabs(point.w - cam.C_world.w) > cam.time_window) return out;
    float3 diff = point.xyz - cam.C_world.xyz;
    float3 P = (cam.R_cw * float4(diff, 0.0f)).xyz;
    if (P.z <= cam.min_z) return out;
    out.d = length(P);
    float x = P.x / P.z;
    float y = P.y / P.z;
    float r = sqrt(x * x + y * y);
    if (r < 1e-8f) r = 1e-8f;
    float rd2, x_pp, y_pp;
    if (cam.prism.w < -997.0f) {
        rd2 = x * x + y * y;
        float radial = 1.0f + rd2 * (cam.radial.x + rd2 * (cam.radial.y + rd2 * (cam.radial.z + rd2 * cam.radial.w)));
        x_pp = x * radial + 2.0f * cam.prism.x * x * y + cam.prism.y * (rd2 + 2.0f * x * x);
        y_pp = y * radial + cam.prism.x * (rd2 + 2.0f * y * y) + 2.0f * cam.prism.y * x * y;
    } else {
        float th = atan(r);
        float th2 = th * th;
        float th4 = th2 * th2;
        float th6 = th4 * th2;
        float th8 = th4 * th4;
        float thd = th * (1.0f + cam.radial.x * th2 + cam.radial.y * th4 + cam.radial.z * th6 + cam.radial.w * th8);
        float scale = th / r;
        float xd = x * scale;
        float yd = y * scale;
        rd2 = xd * xd + yd * yd;
        float ratio = th > 1e-8f ? thd / th : 1.0f;
        x_pp = xd * ratio + 2.0f * cam.prism.x * xd * yd + cam.prism.y * (rd2 + 2.0f * xd * xd) + cam.prism.z * rd2;
        y_pp = yd * ratio + cam.prism.x * (rd2 + 2.0f * yd * yd) + 2.0f * cam.prism.y * xd * yd + cam.prism.w * rd2;
    }
    out.u = cam.intr.x * x_pp + cam.intr.z;
    out.v = cam.intr.y * y_pp + cam.intr.w;
    out.r_px = distance(float2(out.u, out.v), cam.intr.zw);
    if (out.r_px >= cam.max_radius || out.u < 0.0f || out.u >= cam.zscale.x * float(cam.zsize.x) - 1.0f ||
        out.v < 0.0f || out.v >= cam.zscale.y * float(cam.zsize.y) - 1.0f) return out;
    out.ok = true;
    return out;
}

kernel void zbuf(constant Camera &cam [[buffer(0)]],
                 const device float4 *points [[buffer(1)]],
                 device atomic_uint *depth_grid [[buffer(2)]],
                 uint gid [[thread_position_in_grid]]) {
    uint idx = cam.first_point + gid;
    if (idx >= cam.num_points) return;
    Projection p = project(cam, points[idx]);
    if (!p.ok) return;
    int ug = clamp(int(floor(p.u / cam.zscale.x)), 0, cam.zsize.x - 1);
    int vg = clamp(int(floor(p.v / cam.zscale.y)), 0, cam.zsize.y - 1);
    uint depth_fixed = uint(clamp(p.d * 1000.0f, 0.0f, 4294967000.0f));
    atomic_fetch_min_explicit(&depth_grid[vg * cam.zsize.x + ug], depth_fixed, memory_order_relaxed);
}

static inline bool is_covered(constant Camera &cam, float u, float v) {
    int column = clamp(int(u * 32.0f / (cam.zscale.x * float(cam.zsize.x))), 0, 31);
    int row = clamp(int(v * 24.0f / (cam.zscale.y * float(cam.zsize.y))), 0, 23);
    return ((cam.covered[row] >> uint(column)) & 1u) != 0u;
}

static inline float3 srgb_to_linear(float3 c) {
    float3 high = pow((c + 0.055f) / 1.055f, float3(2.4f));
    return select(high, c / 12.92f, c <= float3(0.04045f));
}

static inline float3 linear_to_srgb(float3 c) {
    c = max(c, float3(0.0f));
    float3 high = 1.055f * pow(c, float3(1.0f / 2.4f)) - 0.055f;
    return select(high, 12.92f * c, c <= float3(0.0031308f));
}

static inline float3 sample_bilateral_grid(constant Camera &cam, float3 coordinate) {
    float3 p = clamp(coordinate, float3(0.0f), float3(1.0f)) * float3(2.0f, 2.0f, 3.0f);
    int3 lo = int3(floor(p));
    int3 hi = min(lo + int3(1), int3(2, 2, 3));
    float3 f = p - float3(lo);
    float3 result = float3(0.0f);
    for (int dz = 0; dz <= 1; ++dz) {
        int z = dz == 0 ? lo.z : hi.z;
        float wz = dz == 0 ? 1.0f - f.z : f.z;
        for (int dy = 0; dy <= 1; ++dy) {
            int y = dy == 0 ? lo.y : hi.y;
            float wy = dy == 0 ? 1.0f - f.y : f.y;
            for (int dx = 0; dx <= 1; ++dx) {
                int x = dx == 0 ? lo.x : hi.x;
                float wx = dx == 0 ? 1.0f - f.x : f.x;
                result += cam.grid[(z * 3 + y) * 3 + x].rgb * (wx * wy * wz);
            }
        }
    }
    return result;
}

static inline float3 apply_ppisp_homography(constant Camera &cam, float3 rgb) {
    float total = rgb.r + rgb.g + rgb.b;
    float3 chroma = float3(rgb.r, rgb.g, total);
    float3 t = float3(dot(cam.ppisp_h[0].xyz, chroma), dot(cam.ppisp_h[1].xyz, chroma), dot(cam.ppisp_h[2].xyz, chroma));
    float denominator = max(t.z, 1e-4f * fabs(total) + 1e-8f);
    float scale = total / denominator;
    float red = t.x * scale;
    float green = t.y * scale;
    return clamp(float3(red, green, total - red - green), float3(0.0f), float3(1.0f));
}

kernel void colorize(constant Camera &cam [[buffer(0)]],
                     const device float4 *points [[buffer(1)]],
                     const device uint *depth_grid [[buffer(2)]],
                     device float4 *scores [[buffer(4)]],
                     device uint4 *colors [[buffer(5)]],
                     texture2d<float> image [[texture(0)]],
                     texture2d<float> mask [[texture(1)]],
                     sampler linear_sampler [[sampler(0)]],
                     uint gid [[thread_position_in_grid]]) {
    uint idx = cam.first_point + gid;
    if (idx >= cam.num_points) return;
    Projection p = project(cam, points[idx]);
    if (!p.ok) return;
    float u = p.u, v = p.v, d = p.d;

    // Reject all four bilinear taps if any touches an excluded person pixel.
    if (mask.get_width() > 1) {
        uint2 pixel = uint2(floor(float2(u, v)));
        if (mask.read(pixel).r < 1.0f || mask.read(pixel + uint2(1, 0)).r < 1.0f ||
            mask.read(pixel + uint2(0, 1)).r < 1.0f || mask.read(pixel + uint2(1, 1)).r < 1.0f) return;
    }

    int ug = clamp(int(floor(u / cam.zscale.x)), 0, cam.zsize.x - 1);
    int vg = clamp(int(floor(v / cam.zscale.y)), 0, cam.zsize.y - 1);
    bool moving = cam.ppisp_h[2].w > 0.5f;
    const float empty = 1e9f;
    float cell[9];
    uint nearest = 0xffffffffu;
    for (int dy = -1; dy <= 1; ++dy) {
        for (int dx = -1; dx <= 1; ++dx) {
            int nx = ug + dx, ny = vg + dy;
            uint candidate = 0xffffffffu;
            if (nx >= 0 && nx < cam.zsize.x && ny >= 0 && ny < cam.zsize.y) candidate = depth_grid[ny * cam.zsize.x + nx];
            cell[(dy + 1) * 3 + dx + 1] = candidate == 0xffffffffu ? empty : float(candidate) / 1000.0f;
            if (candidate < nearest) nearest = candidate;
        }
    }
    if (nearest == 0xffffffffu) return;
    float nearest_d = float(nearest) / 1000.0f;
    float tolerance = max(0.03f, 0.01f * nearest_d);
    float rank = 1.0f;
    // A sloping surface puts nearer points in the cells beside it, so the test above calls it hidden.
    // Second chance ("moving scanner" jobs): follow the slope. The gentler side is taken, so a step at an
    // edge does not count as a slope. Such a view ranks below every clear one and is used only without them.
    if (d > nearest_d + tolerance) {
        if (!moving) return;
        float centre = cell[4];
        float across = min(fabs(centre - cell[3]), fabs(cell[5] - centre));
        float down = min(fabs(centre - cell[1]), fabs(cell[7] - centre));
        float slope = (across < 1e8f ? across : 0.0f) + (down < 1e8f ? down : 0.0f);
        float allowed = max(0.03f, 0.01f * min(centre, d)) + slope;
        if (d > centre + allowed || nearest_d < centre - allowed - slope) return;
        rank = 1e-12f;
    }

    float norm_r = p.r_px / cam.max_radius;
    float angle_weight = 1.0f - 0.5f * norm_r * norm_r;
    float dist_weight = pow(max(d, 0.5f), 1.5f);
    float score = angle_weight / dist_weight;
    if (moving) {
        // Something was in front of the scene there, such as the person with the scanner: the last resort.
        if (is_covered(cam, u, v)) rank = 1e-17f;
        // The laser saw this spot when it was scanned, so a photo from that moment sees it too: nobody
        // has walked in between. Steady photos (no motion blur) rank higher.
        float late = (points[idx].w - cam.C_world.w) / max(cam.vignette.w, 1e-3f);
        score *= rank * cam.ppisp_h[1].w / (1.0f + late * late);
    }

    float3 cur = scores[idx].xyz;
    float min_top = min(cur.x, min(cur.y, cur.z));
    if (score <= min_top) return;

    float2 norm_uv = float2((u + 0.5f) / (cam.zscale.x * float(cam.zsize.x)), (v + 0.5f) / (cam.zscale.y * float(cam.zsize.y)));
    float3 rgb = image.sample(linear_sampler, norm_uv).rgb;
    float brightest = max(rgb.r, max(rgb.g, rgb.b)), darkest = min(rgb.r, min(rgb.g, rgb.b));
    if (moving && (brightest >= 0.98f || (brightest >= 0.9f && darkest <= 0.012f))) {  // overexposed or glare: the true colour is lost
        score *= 1e-5f;
        if (score <= min_top) return;
    }

    bool apply_base = cam.log_gain.w > 0.5f;
    bool apply_advanced = cam.ppisp_h[0].w > 0.5f;
    if (apply_base || apply_advanced) {
        float3 lin = srgb_to_linear(rgb);
        if (apply_base) {
            float rn = p.r_px / 1620.0f;
            float r2 = rn * rn;
            float r4 = r2 * r2;
            float r6 = r4 * r2;
            float vignette_log = cam.vignette.x * r2 + cam.vignette.y * r4 + cam.vignette.z * r6;
            float limit = moving ? 1.6f : 0.693147181f;  // self-exposing cameras differ by more than a factor of two
            float3 correction = clamp(cam.log_gain.xyz + float3(vignette_log), float3(-limit), float3(limit));
            lin *= exp(-correction);
        }
        if (apply_advanced) {
            lin = clamp(lin, float3(0.0f), float3(1.0f));
            lin = apply_ppisp_homography(cam, lin);
            float luminance = dot(lin, float3(0.2126f, 0.7152f, 0.0722f));
            float3 grid_gain = sample_bilateral_grid(cam, float3(u / 3840.0f, v / 3840.0f, luminance));
            lin *= exp(clamp(grid_gain, float3(-0.35f), float3(0.35f)));
        }
        // The sRGB round trip lands a hair under the original level (231.9999 for 232);
        // nudge it so an identity correction reproduces the uncorrected colour exactly.
        rgb = linear_to_srgb(lin) + float3(0.002f / 255.0f);
    }

    uint r8 = uint(clamp(rgb.r * 255.0f, 0.0f, 255.0f));
    uint g8 = uint(clamp(rgb.g * 255.0f, 0.0f, 255.0f));
    uint b8 = uint(clamp(rgb.b * 255.0f, 0.0f, 255.0f));
    uint packed = r8 | (g8 << 8) | (b8 << 16);

    if (cur.x <= cur.y && cur.x <= cur.z) { scores[idx].x = score; colors[idx].x = packed; }
    else if (cur.y <= cur.x && cur.y <= cur.z) { scores[idx].y = score; colors[idx].y = packed; }
    else { scores[idx].z = score; colors[idx].z = packed; }
    scores[idx].w += 1.0f;
}

static inline float3 unpack_rgb(uint p) {
    return float3(float(p & 0xFFu), float((p >> 8) & 0xFFu), float((p >> 16) & 0xFFu));
}

static inline uint pack_rgb(float3 c) {
    uint r = uint(rint(clamp(c.r, 0.0f, 255.0f)));
    uint g = uint(rint(clamp(c.g, 0.0f, 255.0f)));
    uint b = uint(rint(clamp(c.b, 0.0f, 255.0f)));
    return r | (g << 8) | (b << 16) | (0xFFu << 24);
}

kernel void resolve(constant Resolve &params [[buffer(0)]],
                    const device float4 *scores [[buffer(1)]],
                    const device uint4 *colors [[buffer(2)]],
                    device uint *final_colors [[buffer(3)]],
                    uint idx [[thread_position_in_grid]]) {
    if (idx >= params.num_points) return;
    float3 s = scores[idx].xyz;
    uint3 c_raw = colors[idx].xyz;
    float threshold = params.outlier_threshold;
    // second-chance and overexposed views count only when there is nothing better
    s = select(s, float3(0.0f), s < float3(1e-4f * max(s.x, max(s.y, s.z))));
    int valid = (s.x > 0.0f ? 1 : 0) + (s.y > 0.0f ? 1 : 0) + (s.z > 0.0f ? 1 : 0);
    if (valid == 0) { final_colors[idx] = pack_rgb(float3(180.0f)); return; }
    if (valid == 1) {
        if (s.x > 0.0f) final_colors[idx] = c_raw.x | (0xFFu << 24);
        else if (s.y > 0.0f) final_colors[idx] = c_raw.y | (0xFFu << 24);
        else final_colors[idx] = c_raw.z | (0xFFu << 24);
        return;
    }
    if (valid == 2) {
        float3 c1, c2; float w1, w2;
        if (s.x > 0.0f && s.y > 0.0f) { c1 = unpack_rgb(c_raw.x); w1 = s.x; c2 = unpack_rgb(c_raw.y); w2 = s.y; }
        else if (s.x > 0.0f && s.z > 0.0f) { c1 = unpack_rgb(c_raw.x); w1 = s.x; c2 = unpack_rgb(c_raw.z); w2 = s.z; }
        else { c1 = unpack_rgb(c_raw.y); w1 = s.y; c2 = unpack_rgb(c_raw.z); w2 = s.z; }
        if (distance(c1, c2) >= threshold) { final_colors[idx] = pack_rgb(w1 >= w2 ? c1 : c2); return; }
        final_colors[idx] = pack_rgb((w1 * c1 + w2 * c2) / (w1 + w2));  // both are > 0, but can be as small as 1e-17
        return;
    }
    float3 c1 = unpack_rgb(c_raw.x), c2 = unpack_rgb(c_raw.y), c3 = unpack_rgb(c_raw.z);
    float3 med = max(min(c1, c2), min(max(c1, c2), c3));
    float d1 = distance(c1, med), d2 = distance(c2, med), d3 = distance(c3, med);
    float3 blended = float3(0.0f);
    float total_w = 0.0f;
    if (d1 < threshold) { blended += s.x * c1; total_w += s.x; }
    if (d2 < threshold) { blended += s.y * c2; total_w += s.y; }
    if (d3 < threshold) { blended += s.z * c3; total_w += s.z; }
    if (total_w > 0.0f) blended /= total_w;
    else {
        blended = c1;
        if (s.y > s.x && s.y >= s.z) blended = c2;
        else if (s.z > s.x && s.z > s.y) blended = c3;
    }
    final_colors[idx] = pack_rgb(blended);
}
"""

struct JobError: Error, CustomStringConvertible { let description: String; init(_ m: String) { description = m } }

struct ViewSpec {
    var path = ""
    var mask: String? = nil
    var values = [Float](repeating: 0, count: 24)
    var time: Float = 0
    var window: Float = 0
    var moving: [Float] = [1, 0]  // rank of this photo, seconds over which it loses rank
    var covered = [UInt32](repeating: 0, count: 24)
    var photometric = [Float](repeating: 0, count: 6)
    var ppispH: [Float] = [1, 0, 0, 0, 1, 0, 0, 0, 1]
    var grid = [Float](repeating: 0, count: 108)
}

struct Reader {
    let data: Data
    var offset = 0
    mutating func need(_ n: Int) throws { if n < 0 || offset + n > data.count { throw JobError("Truncated job") } }
    mutating func u32() throws -> UInt32 {
        try need(4)
        let v = data.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: offset, as: UInt32.self) }
        offset += 4
        return UInt32(littleEndian: v)
    }
    mutating func floats(_ n: Int) throws -> [Float] {
        try need(n * 4)
        var a = [Float](repeating: 0, count: n)
        a.withUnsafeMutableBytes { dst in _ = data.copyBytes(to: dst, from: offset..<(offset + n * 4)) }
        offset += n * 4
        return a
    }
    mutating func string() throws -> String {
        let n = Int(try u32())
        if n == 0 || n > 32768 { throw JobError("Invalid path length") }
        try need(n)
        guard let s = String(data: data.subdata(in: offset..<(offset + n)), encoding: .utf8) else { throw JobError("Invalid path encoding") }
        offset += n
        return s
    }
}

final class Slot {
    var image: MTLTexture?
    var mask: MTLTexture?
    var error: Error?
    let ready = DispatchSemaphore(value: 0)
}

func run() throws -> Int32 {
    var job: String?, out: String?, probe = false
    var radiusOverride: Float?
    var args = CommandLine.arguments.dropFirst().makeIterator()
    while let arg = args.next() {
        if arg == "--help" {
            print("metal_colorizer --job RVC1.bin --out RGB8.bin [--max-radius PIXELS]\n--probe: verify the Metal device and kernels")
            return 0
        }
        if arg == "--probe" { probe = true; continue }
        guard let value = args.next() else { throw JobError("Missing argument") }
        switch arg {
        case "--job": job = value
        case "--out": out = value
        case "--device", "--shaders": break  // accepted for command-line compatibility
        case "--max-radius": radiusOverride = Float(value)
        default: throw JobError("Unknown argument: \(arg)")
        }
    }
    guard let device = MTLCreateSystemDefaultDevice() else { throw JobError("No Metal device") }
    let options = MTLCompileOptions()
    if #available(macOS 15.0, *) { options.mathMode = .safe } else { options.fastMathEnabled = false }
    let library = try device.makeLibrary(source: shaderSource, options: options)
    func pipeline(_ name: String) throws -> MTLComputePipelineState {
        guard let f = library.makeFunction(name: name) else { throw JobError("Missing kernel \(name)") }
        return try device.makeComputePipelineState(function: f)
    }
    let zbufPipeline = try pipeline("zbuf"), colorPipeline = try pipeline("colorize"), resolvePipeline = try pipeline("resolve")
    print("Metal device: \(device.name)")
    if probe { return 0 }
    guard let job, let out else { throw JobError("--job and --out are required") }

    let started = Date()
    var reader = Reader(data: try Data(contentsOf: URL(fileURLWithPath: job), options: .alwaysMapped))
    try reader.need(4)
    var magic = [UInt8](reader.data.subdata(in: 0..<4)); reader.offset = 4
    let n = Int(try reader.u32()), viewCount = Int(try reader.u32())
    let moving = magic[0] == 0x52 && magic[1] == 0x56 && magic[2] == 0x53  // "RVS": RVT with a moving scanner
    let timed = moving || (magic[0] == 0x52 && magic[1] == 0x56 && magic[2] == 0x54)  // "RVT"
    if timed { magic[2] = 0x43 }
    let tag = String(bytes: magic, encoding: .ascii) ?? ""
    guard ["RVC1", "RVC2", "RVC3", "RVC4", "RVC5", "RVC6"].contains(tag), n > 0, viewCount > 0, viewCount <= 1_000_000 else {
        throw JobError("Invalid job header")
    }
    let masked = ["RVC2", "RVC4", "RVC6"].contains(tag)
    let advanced = ["RVC5", "RVC6"].contains(tag)
    let photometric = ["RVC3", "RVC4", "RVC5", "RVC6"].contains(tag)

    try reader.need(n * 16)
    guard n * 16 <= device.maxBufferLength,
          let points = device.makeBuffer(length: n * 16, options: .storageModeShared),
          let scores = device.makeBuffer(length: n * 16, options: .storageModePrivate),
          let colors = device.makeBuffer(length: n * 16, options: .storageModePrivate),
          let output = device.makeBuffer(length: n * 4, options: .storageModeShared),
          let depth = device.makeBuffer(length: 960 * 960 * 4, options: .storageModePrivate) else {
        throw JobError("Cloud exceeds GPU buffer limit")
    }
    reader.data.withUnsafeBytes { src in points.contents().copyMemory(from: src.baseAddress! + reader.offset, byteCount: n * 16) }
    reader.offset += n * 16

    var views = [ViewSpec](repeating: ViewSpec(), count: viewCount)
    for i in 0..<viewCount {
        views[i].path = try reader.string()
        views[i].values = try reader.floats(24)
        if timed {
            let gate = try reader.floats(2)
            guard gate[0].isFinite, gate[1].isFinite, gate[1] >= 0 else { throw JobError("Invalid view time gate") }
            views[i].time = gate[0]; views[i].window = gate[1]
            if moving {
                views[i].moving = try reader.floats(2)
                guard views[i].moving.allSatisfy({ $0.isFinite && $0 > 0 }) else { throw JobError("Invalid view rank") }
                for row in 0..<24 { views[i].covered[row] = try reader.u32() }
            }
        }
        if masked { views[i].mask = try reader.string() }
        if photometric {
            views[i].photometric = try reader.floats(6)
            if views[i].photometric.contains(where: { !$0.isFinite || abs($0) > 4 }) { throw JobError("Invalid photometric coefficients") }
        }
        if advanced {
            views[i].ppispH = try reader.floats(9)
            views[i].grid = try reader.floats(108)
            if views[i].ppispH.contains(where: { !$0.isFinite || abs($0) > 4 }) { throw JobError("Invalid PPISP homography coefficients") }
            if views[i].grid.contains(where: { !$0.isFinite || abs($0) > 0.350001 }) { throw JobError("Invalid bilateral-grid coefficients") }
            if abs(views[i].ppispH[8] - 1) > 1e-5 { throw JobError("PPISP homography must be normalized with H[8]=1") }
        }
    }

    // Scan-ordered clouds let a time-gated view touch only its own slice of the buffer.
    let pointFloats = points.contents().bindMemory(to: Float.self, capacity: n * 4)
    var scanOrdered = timed
    if timed {
        var previous = -Float.infinity
        for i in 0..<n {
            let t = pointFloats[i * 4 + 3]
            if t < previous { scanOrdered = false; break }
            previous = t
        }
    }
    func firstIndex(timeAtLeast t: Float) -> Int {
        var lo = 0, hi = n
        while lo < hi { let mid = (lo + hi) / 2; if pointFloats[mid * 4 + 3] < t { lo = mid + 1 } else { hi = mid } }
        return lo
    }
    func firstIndex(timeAbove t: Float) -> Int {
        var lo = 0, hi = n
        while lo < hi { let mid = (lo + hi) / 2; if pointFloats[mid * 4 + 3] <= t { lo = mid + 1 } else { hi = mid } }
        return lo
    }

    guard let queue = device.makeCommandQueue() else { throw JobError("No command queue") }
    let samplerDescriptor = MTLSamplerDescriptor()
    samplerDescriptor.minFilter = .linear; samplerDescriptor.magFilter = .linear
    samplerDescriptor.sAddressMode = .clampToEdge; samplerDescriptor.tAddressMode = .clampToEdge
    guard let sampler = device.makeSamplerState(descriptor: samplerDescriptor) else { throw JobError("No sampler") }
    let whiteDescriptor = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .r8Unorm, width: 1, height: 1, mipmapped: false)
    guard let white = device.makeTexture(descriptor: whiteDescriptor) else { throw JobError("No texture") }
    var one: UInt8 = 255
    white.replace(region: MTLRegionMake2D(0, 0, 1, 1), mipmapLevel: 0, withBytes: &one, bytesPerRow: 1)

    let loader = MTKTextureLoader(device: device)
    let loadOptions: [MTKTextureLoader.Option: Any] = [
        .SRGB: false, .generateMipmaps: false,
        .textureUsage: NSNumber(value: MTLTextureUsage.shaderRead.rawValue),
        .textureStorageMode: NSNumber(value: MTLStorageMode.private.rawValue)]
    let loadQueue = DispatchQueue(label: "decode", qos: .userInitiated, attributes: .concurrent)
    let lookahead = max(2, min(8, ProcessInfo.processInfo.activeProcessorCount))
    var slots = [Int: Slot]()
    var scheduled = 0
    func schedule(upTo limit: Int) {
        while scheduled < min(limit, viewCount) {
            let slot = Slot(), spec = views[scheduled]
            slots[scheduled] = slot
            loadQueue.async {
                do {
                    slot.image = try loader.newTexture(URL: URL(fileURLWithPath: spec.path), options: loadOptions)
                    if let mask = spec.mask {
                        slot.mask = try loader.newTexture(URL: URL(fileURLWithPath: mask), options: loadOptions)
                    }
                } catch { slot.error = error }
                slot.ready.signal()
            }
            scheduled += 1
        }
    }

    let inFlight = DispatchSemaphore(value: 3)
    let cameraLength = 928
    var evaluated = 0
    for i in 0..<viewCount {
        schedule(upTo: i + lookahead)
        let slot = slots.removeValue(forKey: i)!
        slot.ready.wait()
        if let error = slot.error { throw JobError("Cannot decode \(views[i].path): \(error.localizedDescription)") }
        let texture = slot.image!
        let spec = views[i], v = spec.values
        if let mask = slot.mask, mask.width != texture.width || mask.height != texture.height {
            throw JobError("Person mask dimensions mismatch")
        }
        var first = 0, end = n
        if scanOrdered && spec.window > 0 {
            first = firstIndex(timeAtLeast: spec.time - spec.window)
            end = firstIndex(timeAbove: spec.time + spec.window)
        }
        if end > first {
            guard let ubo = device.makeBuffer(length: cameraLength, options: .storageModeShared) else { throw JobError("No uniform buffer") }
            let raw = ubo.contents()
            raw.initializeMemory(as: UInt8.self, repeating: 0, count: cameraLength)
            let f = raw.bindMemory(to: Float.self, capacity: cameraLength / 4)
            for r in 0..<3 { for c in 0..<3 { f[c * 4 + r] = v[r * 3 + c] } }
            f[15] = 1
            f[16] = v[9]; f[17] = v[10]; f[18] = v[11]; f[19] = spec.time
            f[20] = v[12]; f[21] = v[13]; f[22] = v[14]; f[23] = v[15]
            f[24] = v[16]; f[25] = v[17]; f[26] = v[20]; f[27] = v[21]
            f[28] = v[18]; f[29] = v[19]; f[30] = v[22]; f[31] = v[23]
            let w = Float(texture.width), h = Float(texture.height)
            raw.storeBytes(of: Int32(960), toByteOffset: 128, as: Int32.self)
            raw.storeBytes(of: Int32(960), toByteOffset: 132, as: Int32.self)
            f[34] = w / 960; f[35] = h / 960
            f[36] = 0.15
            f[37] = radiusOverride ?? (v[23] < -997 ? hypotf(w * 0.5, h * 0.5) : 1620 * min(w, h) / 3840)
            raw.storeBytes(of: UInt32(end), toByteOffset: 152, as: UInt32.self)
            f[39] = spec.window
            f[40] = spec.photometric[0]; f[41] = spec.photometric[1]; f[42] = spec.photometric[2]
            f[43] = (photometric && spec.photometric.contains(where: { $0 != 0 })) ? 1 : 0
            f[44] = spec.photometric[3]; f[45] = spec.photometric[4]; f[46] = spec.photometric[5]
            if moving { f[47] = spec.moving[1]; f[55] = spec.moving[0]; f[59] = 1 }
            if advanced {
                for row in 0..<3 { for col in 0..<3 { f[48 + row * 4 + col] = spec.ppispH[row * 3 + col] } }
                f[51] = 1
                for node in 0..<36 { for ch in 0..<3 { f[60 + node * 4 + ch] = spec.grid[node * 3 + ch] } }
            }
            raw.storeBytes(of: UInt32(first), toByteOffset: 816, as: UInt32.self)
            for row in 0..<24 { raw.storeBytes(of: spec.covered[row], toByteOffset: 832 + row * 4, as: UInt32.self) }

            inFlight.wait()
            guard let commands = queue.makeCommandBuffer(), let blit = commands.makeBlitCommandEncoder() else { throw JobError("No command buffer") }
            blit.fill(buffer: depth, range: 0..<depth.length, value: 0xFF)
            blit.endEncoding()
            guard let encoder = commands.makeComputeCommandEncoder() else { throw JobError("No compute encoder") }
            let grid = MTLSize(width: end - first, height: 1, depth: 1)
            encoder.setBuffer(ubo, offset: 0, index: 0)
            encoder.setBuffer(points, offset: 0, index: 1)
            encoder.setBuffer(depth, offset: 0, index: 2)
            encoder.setComputePipelineState(zbufPipeline)
            encoder.dispatchThreads(grid, threadsPerThreadgroup: MTLSize(width: min(256, zbufPipeline.maxTotalThreadsPerThreadgroup), height: 1, depth: 1))
            encoder.setComputePipelineState(colorPipeline)
            encoder.setBuffer(scores, offset: 0, index: 4)
            encoder.setBuffer(colors, offset: 0, index: 5)
            encoder.setTexture(texture, index: 0)
            encoder.setTexture(slot.mask ?? white, index: 1)
            encoder.setSamplerState(sampler, index: 0)
            encoder.dispatchThreads(grid, threadsPerThreadgroup: MTLSize(width: min(256, colorPipeline.maxTotalThreadsPerThreadgroup), height: 1, depth: 1))
            encoder.endEncoding()
            commands.addCompletedHandler { _ in inFlight.signal() }
            commands.commit()
            evaluated += end - first
        }
        if (i + 1) % 25 == 0 || i + 1 == viewCount { print("Metal frames \(i + 1)/\(viewCount)") }
    }

    guard let params = device.makeBuffer(length: 8, options: .storageModeShared),
          let commands = queue.makeCommandBuffer(), let encoder = commands.makeComputeCommandEncoder() else { throw JobError("No command buffer") }
    params.contents().storeBytes(of: UInt32(n), as: UInt32.self)
    params.contents().storeBytes(of: Float(45), toByteOffset: 4, as: Float.self)
    encoder.setComputePipelineState(resolvePipeline)
    encoder.setBuffer(params, offset: 0, index: 0)
    encoder.setBuffer(scores, offset: 0, index: 1)
    encoder.setBuffer(colors, offset: 0, index: 2)
    encoder.setBuffer(output, offset: 0, index: 3)
    encoder.dispatchThreads(MTLSize(width: n, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: min(256, resolvePipeline.maxTotalThreadsPerThreadgroup), height: 1, depth: 1))
    encoder.endEncoding()
    commands.commit()
    commands.waitUntilCompleted()
    if let error = commands.error { throw JobError("Metal failed: \(error.localizedDescription)") }

    let result = Data(bytesNoCopy: output.contents(), count: n * 4, deallocator: .none)
    try result.write(to: URL(fileURLWithPath: out))
    let seconds = Date().timeIntervalSince(started)
    print(String(format: "Metal done: %d points, %d views, %.1f s, %.1f%% of point-view pairs evaluated", n, viewCount, seconds,
                 100 * Double(evaluated) / (Double(n) * Double(viewCount))))
    return 0
}

setvbuf(stdout, nil, _IOLBF, 0)
do { exit(try run()) } catch {
    FileHandle.standardError.write("metal_colorizer: \(error)\n".data(using: .utf8)!)
    exit(1)
}
