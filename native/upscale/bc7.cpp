// BC7 on the graphics device: modes 1, 3, 5, 6 and 7 with a least-squares refinement, one block per invocation.
// Block layouts and tables are those of the format (Khronos Data Format Specification, chapter BPTC).
#include "upscaler.hpp"

#include <algorithm>
#include <cstring>

namespace {
const char shader[] = R"(#version 450
layout(binding = 0) readonly buffer source { uint pixels[]; };
layout(binding = 1) writeonly buffer target { uvec4 blocks[]; };
layout(push_constant) uniform parameter { int columns, rows; } p;

const uint partitions[64] = uint[](
    0xccccu, 0x8888u, 0xeeeeu, 0xecc8u, 0xc880u, 0xfeecu, 0xfec8u, 0xec80u, 0xc800u, 0xffecu, 0xfe80u, 0xe800u, 0xffe8u, 0xff00u, 0xfff0u, 0xf000u,
    0xf710u, 0x008eu, 0x7100u, 0x08ceu, 0x008cu, 0x7310u, 0x3100u, 0x8cceu, 0x088cu, 0x3110u, 0x6666u, 0x366cu, 0x17e8u, 0x0ff0u, 0x718eu, 0x399cu,
    0xaaaau, 0xf0f0u, 0x5a5au, 0x33ccu, 0x3c3cu, 0x55aau, 0x9696u, 0xa55au, 0x73ceu, 0x13c8u, 0x324cu, 0x3bdcu, 0x6996u, 0xc33cu, 0x9966u, 0x0660u,
    0x0272u, 0x04e4u, 0x4e40u, 0x2720u, 0xc936u, 0x936cu, 0x39c6u, 0x639cu, 0x9336u, 0x9cc6u, 0x817eu, 0xe718u, 0xccf0u, 0x0fccu, 0x7744u, 0xee22u);
const int anchors[64] = int[](
    15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 2, 8, 2, 2, 8, 8, 15, 2, 8, 2, 2, 8, 8, 2, 2,
    15, 15, 6, 8, 2, 8, 15, 15, 2, 8, 2, 2, 2, 15, 15, 6, 6, 2, 6, 8, 15, 15, 2, 2, 15, 15, 15, 15, 15, 2, 2, 15);
const float weights2[4] = float[](0, 21, 43, 64);
const float weights3[8] = float[](0, 9, 18, 27, 37, 46, 55, 64);
const float weights4[16] = float[](0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64);

vec4 texel[16];
bool opaque;

float weight(int bits, int i) { return bits == 2 ? weights2[i] : bits == 3 ? weights3[i] : weights4[i]; }

// Main direction of the texels in mask. use picks the channels. The result is what a line leaves over.
float line(uint mask, vec4 use, out vec4 middle, out vec4 direction) {
    vec4 sum = vec4(0); float n = 0;
    for (int i = 0; i < 16; i++) if ((mask >> i & 1u) != 0u) { sum += texel[i]; n++; }
    middle = sum / n;
    mat4 spread = mat4(0);
    for (int i = 0; i < 16; i++) if ((mask >> i & 1u) != 0u) { const vec4 d = (texel[i] - middle) * use; spread += outerProduct(d, d); }
    vec4 v = vec4(spread[0][0], spread[1][1], spread[2][2], spread[3][3]);
    const float total = v.x + v.y + v.z + v.w;
    direction = vec4(0);
    if (total < 1e-3) return 0.0;
    const float most = max(max(v.x, v.y), max(v.z, v.w));
    v = v.x == most ? spread[0] : v.y == most ? spread[1] : v.z == most ? spread[2] : spread[3];
    for (int i = 0; i < 4; i++) { v = spread * v; v /= max(1e-20, max(max(abs(v.x), abs(v.y)), max(abs(v.z), abs(v.w)))); }
    direction = normalize(v);
    return max(0.0, total - dot(direction, spread * direction));
}

struct Fit { ivec4 low, high; int indices[16]; float error; }; // endpoints as stored, parity bits included at the bottom

// How a mode stores endpoints. kind: 6: 7 bits and a parity bit each, all channels. 1: 6 bits, one parity bit for both.
// 7: 5 bits and a parity bit each. 3: 7 bits and a parity bit each, no alpha. 5: 7 bits, no parity.
ivec4 pack(int kind, vec4 v, int parity) {
    if (kind == 6 || kind == 3) return clamp(ivec4(floor((v - float(parity)) * 0.5 + 0.5)), 0, 127) * 2 + parity;
    if (kind == 1) return clamp(ivec4(floor((v * (127.0 / 255.0) - float(parity)) * 0.5 + 0.5)), 0, 63) * 2 + parity;
    if (kind == 7) return clamp(ivec4(floor((v * (63.0 / 255.0) - float(parity)) * 0.5 + 0.5)), 0, 31) * 2 + parity;
    return clamp(ivec4(floor(v * (127.0 / 255.0) + 0.5)), 0, 127);
}
vec4 unpack(int kind, ivec4 v) {
    if (kind == 6 || kind == 3) return vec4(v);
    if (kind == 7) return vec4((v << 2) | (v >> 4));
    return vec4((v << 1) | (v >> 6));
}
float distance2(vec4 a, vec4 b, vec4 use) { const vec4 d = (a - b) * use; return dot(d, d); }

void store(int kind, vec4 use, vec4 a, vec4 b, out ivec4 low, out ivec4 high) {
    if (kind == 5) { low = pack(5, a, 0); high = pack(5, b, 0); return; }
    if (kind == 1) {
        const ivec4 l0 = pack(1, a, 0), h0 = pack(1, b, 0), l1 = pack(1, a, 1), h1 = pack(1, b, 1);
        const bool odd = distance2(unpack(1, l1), a, use) + distance2(unpack(1, h1), b, use) < distance2(unpack(1, l0), a, use) + distance2(unpack(1, h0), b, use);
        low = odd ? l1 : l0; high = odd ? h1 : h0;
        return;
    }
    const bool solid = kind == 6 && opaque; // 255 needs the parity bit
    const ivec4 l0 = pack(kind, a, 0), l1 = pack(kind, a, 1), h0 = pack(kind, b, 0), h1 = pack(kind, b, 1);
    low = solid || distance2(unpack(kind, l1), a, use) < distance2(unpack(kind, l0), a, use) ? l1 : l0;
    high = solid || distance2(unpack(kind, h1), b, use) < distance2(unpack(kind, h0), b, use) ? h1 : h0;
}

Fit fit(int kind, int bits, uint mask, vec4 use) {
    vec4 middle, direction;
    line(mask, use, middle, direction);
    float first = 1e9, last = -1e9;
    for (int i = 0; i < 16; i++) if ((mask >> i & 1u) != 0u) { const float t = dot((texel[i] - middle) * use, direction); first = min(first, t); last = max(last, t); }
    vec4 a = clamp(middle + direction * first, 0.0, 255.0), b = clamp(middle + direction * last, 0.0, 255.0);
    Fit best;
    best.error = 1e30;
    const int count = 1 << bits;
    for (int round = 0; round < 3; round++) {
        Fit f;
        store(kind, use, a, b, f.low, f.high);
        const vec4 l = unpack(kind, f.low), h = unpack(kind, f.high);
        f.error = 0.0;
        float aa = 0, ab = 0, bb = 0; vec4 x = vec4(0), y = vec4(0);
        for (int i = 0; i < 16; i++) {
            f.indices[i] = 0;
            if ((mask >> i & 1u) == 0u) continue;
            float least = 1e30;
            for (int j = 0; j < count; j++) {
                const float w = weight(bits, j);
                const float e = distance2(floor((l * (64.0 - w) + h * w + 32.0) / 64.0), texel[i], use);
                if (e < least) { least = e; f.indices[i] = j; }
            }
            f.error += least;
            const float w = weight(bits, f.indices[i]) / 64.0;
            aa += (1 - w) * (1 - w); ab += w * (1 - w); bb += w * w; x += (1 - w) * texel[i]; y += w * texel[i];
        }
        if (f.error < best.error) best = f; else break;
        const float det = aa * bb - ab * ab;
        if (det < 1e-3 || f.error == 0.0) break;
        a = clamp((bb * x - ab * y) / det, 0.0, 255.0);
        b = clamp((aa * y - ab * x) / det, 0.0, 255.0);
    }
    return best;
}

// The first index of a subset is stored without its top bit.
void settle(inout Fit f, int bits, uint mask, int anchor) {
    if (f.indices[anchor] < (1 << (bits - 1))) return;
    const ivec4 t = f.low; f.low = f.high; f.high = t;
    for (int i = 0; i < 16; i++) if ((mask >> i & 1u) != 0u) f.indices[i] = (1 << bits) - 1 - f.indices[i];
}

uvec4 block; int filled;
void put(int value, int bits) {
    const int word = filled >> 5, shift = filled & 31;
    block[word] |= uint(value) << shift;
    if (shift + bits > 32) block[word + 1] |= uint(value) >> (32 - shift);
    filled += bits;
}
void start(int mode) { block = uvec4(0); filled = 0; put(1 << mode, mode + 1); }

void main() {
    if (gl_GlobalInvocationID.x >= p.columns || gl_GlobalInvocationID.y >= p.rows) return;
    const ivec2 at = ivec2(gl_GlobalInvocationID.xy);
    opaque = true;
    bool clear = true;
    for (int i = 0; i < 16; i++) {
        texel[i] = floor(unpackUnorm4x8(pixels[(at.y * 4 + (i >> 2)) * p.columns * 4 + at.x * 4 + (i & 3)]) * 255.0 + 0.5);
        opaque = opaque && texel[i].a == 255.0;
        clear = clear && texel[i].a == 0.0;
    }
    const uint all_ = 0xffffu;
    const vec4 rgb = vec4(1, 1, 1, 0);
    Fit one = fit(6, 4, all_, vec4(1));
    float least = one.error;
    settle(one, 4, all_, 0);
    start(6);
    for (int c = 0; c < 4; c++) { put(one.low[c] >> 1, 7); put(one.high[c] >> 1, 7); }
    put(one.low.r & 1, 1); put(one.high.r & 1, 1);
    for (int i = 0; i < 16; i++) put(one.indices[i], i == 0 ? 3 : 4);
    uvec4 result = block;

    if (!opaque && least > 0.0) {
        // Mode 5: alpha has endpoints and indices of its own.
        Fit f = fit(5, 2, all_, rgb);
        float lo = 255, hi = 0;
        for (int i = 0; i < 16; i++) { lo = min(lo, texel[i].a); hi = max(hi, texel[i].a); }
        float error = f.error;
        int covers[16];
        for (int i = 0; i < 16; i++) {
            float nearest = 1e30;
            for (int j = 0; j < 4; j++) {
                const float d = floor((lo * (64.0 - weights2[j]) + hi * weights2[j] + 32.0) / 64.0) - texel[i].a;
                if (d * d < nearest) { nearest = d * d; covers[i] = j; }
            }
            error += nearest;
        }
        if (error < least) {
            least = error;
            settle(f, 2, all_, 0);
            const bool turned = covers[0] > 1;
            start(5); put(0, 2);
            for (int c = 0; c < 3; c++) { put(f.low[c], 7); put(f.high[c], 7); }
            put(int(turned ? hi : lo), 8); put(int(turned ? lo : hi), 8);
            for (int i = 0; i < 16; i++) put(f.indices[i], i == 0 ? 1 : 2);
            for (int i = 0; i < 16; i++) put(turned ? 3 - covers[i] : covers[i], i == 0 ? 1 : 2);
            result = block;
        }
    }
    if (least > 24.0 && !clear) {
        // Two lines instead of one: the partitions that leave least over are tried in full.
        const vec4 use = opaque ? rgb : vec4(1);
        const int tries = 4;
        float left[tries]; int which[tries];
        for (int k = 0; k < tries; k++) { left[k] = 1e30; which[k] = 0; }
        for (int s = 0; s < 64; s++) {
            vec4 m, d;
            float rest = line(partitions[s], use, m, d);
            if (rest < left[tries - 1]) rest += line(~partitions[s] & all_, use, m, d);
            int k = tries - 1;
            if (rest >= left[k]) continue;
            for (; k > 0 && left[k - 1] > rest; k--) { left[k] = left[k - 1]; which[k] = which[k - 1]; }
            left[k] = rest; which[k] = s;
        }
        for (int t = 0; t < tries * (opaque ? 2 : 1); t++) {
            const int s = which[t % tries], kind = !opaque ? 7 : t < tries ? 1 : 3, bits = kind == 1 ? 3 : 2;
            const uint second = partitions[s], first = ~second & all_;
            Fit f = fit(kind, bits, first, use), g = fit(kind, bits, second, use);
            if (f.error + g.error >= least) continue;
            least = f.error + g.error;
            settle(f, bits, first, 0); settle(g, bits, second, anchors[s]);
            start(kind); put(s, 6);
            const int size = kind == 1 ? 6 : kind == 3 ? 7 : 5;
            for (int c = 0; c < (opaque ? 3 : 4); c++) { put(f.low[c] >> 1, size); put(f.high[c] >> 1, size); put(g.low[c] >> 1, size); put(g.high[c] >> 1, size); }
            put(f.low.r & 1, 1); if (kind != 1) put(f.high.r & 1, 1);
            put(g.low.r & 1, 1); if (kind != 1) put(g.high.r & 1, 1);
            for (int i = 0; i < 16; i++) put((second >> i & 1u) != 0u ? g.indices[i] : f.indices[i], i == 0 || i == anchors[s] ? bits - 1 : bits);
            result = block;
        }
    }
    blocks[at.y * p.columns + at.x] = result;
})";
} // namespace

ARK_API int ark_encode_bc7(ark_upscaler* engine, const uint8_t* input, int32_t width, int32_t height, int32_t stride, uint8_t* output) {
    return guarded([&] {
        if (!engine || !input || !output || width < 4 || height < 4 || width % 4 || height % 4 || width > 16384 || height > 16384) throw Failure{"Invalid arguments"};
        if (!engine->device) throw Failure{"BC7 needs a Vulkan device"};
        const ptrdiff_t row = stride ? stride : ptrdiff_t(width) * 4;
        std::lock_guard lock(engine->gpu);
        ncnn::Option option = engine->option;
        if (!engine->bc7) {
            std::vector<uint32_t> spirv;
            if (ncnn::compile_spirv_module(shader, sizeof shader - 1, option, spirv)) throw Failure{"The BC7 shader did not compile"};
            auto pipeline = std::make_unique<ncnn::Pipeline>(engine->device);
            pipeline->set_local_size_xyz(8, 8, 1);
            if (pipeline->create(spirv.data(), spirv.size() * 4, {})) throw Failure{"The device does not take the BC7 shader"};
            engine->bc7 = std::move(pipeline);
            engine->remember();
        }
        auto* const blobs = engine->device->acquire_blob_allocator();
        auto* const staging = engine->device->acquire_staging_allocator();
        option.blob_vkallocator = option.workspace_vkallocator = blobs;
        option.staging_vkallocator = staging;
        bool ok = true;
        // Strips of about a megapixel, so that whatever else uses the device gets its turn.
        const int columns = width / 4, strip = std::clamp((1 << 20) / 16 / columns, 1, height / 4);
        for (int top = 0; top < height / 4 && ok; top += strip) {
            const int rows = std::min(strip, height / 4 - top);
            ncnn::Mat pixels(width, rows * 4, size_t(4));
            for (int y = 0; y < rows * 4; ++y) std::memcpy(pixels.row<uint32_t>(y), input + row * (ptrdiff_t(top) * 4 + y), size_t(width) * 4);
            ncnn::VkCompute cmd(engine->device);
            ncnn::VkMat source, target;
            cmd.record_clone(pixels, source, option);
            target.create(columns * 4, rows, size_t(4), 1, blobs);
            if (source.empty() || target.empty()) { ok = false; break; }
            std::vector<ncnn::vk_constant_type> constants(2);
            constants[0].i = columns; constants[1].i = rows;
            ncnn::VkMat area;
            area.w = columns; area.h = rows; area.c = 1;
            cmd.record_pipeline(engine->bc7.get(), {source, target}, constants, area);
            ncnn::Mat result;
            cmd.record_clone(target, result, option);
            ok = !cmd.submit_and_wait() && !result.empty();
            if (ok) std::memcpy(output + size_t(top) * width * 4, result.data, size_t(rows) * width * 4);
        }
        engine->device->reclaim_blob_allocator(blobs);
        engine->device->reclaim_staging_allocator(staging);
        if (!ok) throw Failure{"BC7 encoding failed on the device"};
    });
}
