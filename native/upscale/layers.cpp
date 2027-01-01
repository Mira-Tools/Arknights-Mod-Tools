// The layers of waifu2x's swin_unet_v3 that ncnn has no equivalent for, on the CPU and as compute shaders.
// Written after nunif (MIT): RMSNorm2d, SwiGLU and WindowMHA2dV2 with RoPE2d.
// Silu stands in for ncnn's Swish, which dispatches one long row: more than 65535 groups of it, the limit of most
// devices, are left out without an error once a tile with 64 channels passes 256 to 362 texels.
#include "layers.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <layer.h>
#include <vector>

namespace {
constexpr int window = 8, tokens = window * window, max_head = 64;

#if NCNN_VULKAN
struct Shader {
    ncnn::Pipeline* pipeline = nullptr;
    int create(const ncnn::VulkanDevice* device, const char* source, const ncnn::Option& opt, int constant) {
        std::vector<uint32_t> spirv;
        if (ncnn::compile_spirv_module(source, int(strlen(source)), opt, spirv)) return -1;
        std::vector<ncnn::vk_specialization_type> constants(constant ? 1 : 0);
        if (constant) constants[0].i = constant;
        pipeline = new ncnn::Pipeline(device);
        pipeline->set_local_size_xyz(window, window, 1);
        return pipeline->create(spirv.data(), spirv.size() * 4, constants);
    }
    void destroy() { delete pipeline; pipeline = nullptr; }
    // Works on whole columns of channels, so the shader is dispatched over one plane of w x h.
    void record(ncnn::VkCompute& cmd, std::vector<ncnn::VkMat> bindings, int w, int h, int slices, int extra) const {
        const auto &in = bindings[0], &out = bindings[1];
        std::vector<ncnn::vk_constant_type> constants(6);
        const int values[] = {in.w, in.h, int(in.cstep), int(out.cstep), out.c, extra};
        for (int i = 0; i < 6; ++i) constants[i].i = values[i];
        ncnn::VkMat area;
        area.w = w; area.h = h; area.c = slices;
        cmd.record_pipeline(pipeline, bindings, constants, area);
    }
};
// The macros behind buffer_st4 do not bracket the value.
#define PUSH "layout(push_constant) uniform parameter { int w, h, step, outstep, c, extra; } p;\n"

const char norm_shader[] = R"(#version 450
layout(binding = 0) readonly buffer source { sfpvec4 source_data[]; };
layout(binding = 1) writeonly buffer target { sfpvec4 target_data[]; };
layout(binding = 2) readonly buffer gamma { sfpvec4 gamma_data[]; };
)" PUSH R"(
void main() {
    if (gl_GlobalInvocationID.x >= p.w || gl_GlobalInvocationID.y >= p.h) return;
    const int i = int(gl_GlobalInvocationID.y) * p.w + int(gl_GlobalInvocationID.x);
    float sum = 0.0; // squares do not fit fp16
    for (int z = 0; z < p.c; z++) { vec4 v = vec4(buffer_ld4(source_data, z * p.step + i)); sum += dot(v, v); }
    const afp scale = afp(inversesqrt(sum / float(p.c * 4) + 1e-5));
    for (int z = 0; z < p.c; z++)
        buffer_st4(target_data, z * p.outstep + i, (buffer_ld4(source_data, z * p.step + i) * buffer_ld4(gamma_data, z) * scale));
})";

const char silu_shader[] = R"(#version 450
layout(binding = 0) readonly buffer source { sfpvec4 source_data[]; };
layout(binding = 1) writeonly buffer target { sfpvec4 target_data[]; };
)" PUSH R"(
void main() {
    if (gl_GlobalInvocationID.x >= p.w || gl_GlobalInvocationID.y >= p.h) return;
    const int z = int(gl_GlobalInvocationID.z), i = int(gl_GlobalInvocationID.y) * p.w + int(gl_GlobalInvocationID.x);
    const afpvec4 a = buffer_ld4(source_data, z * p.step + i);
    buffer_st4(target_data, z * p.outstep + i, (a / (afpvec4(1.0) + exp(-a))));
})";

const char gate_shader[] = R"(#version 450
layout(binding = 0) readonly buffer source { sfpvec4 source_data[]; };
layout(binding = 1) writeonly buffer target { sfpvec4 target_data[]; };
)" PUSH R"(
void main() {
    if (gl_GlobalInvocationID.x >= p.w || gl_GlobalInvocationID.y >= p.h) return;
    const int z = int(gl_GlobalInvocationID.z), i = int(gl_GlobalInvocationID.y) * p.w + int(gl_GlobalInvocationID.x);
    const afpvec4 a = buffer_ld4(source_data, z * p.step + i), b = buffer_ld4(source_data, (z + p.c) * p.step + i);
    buffer_st4(target_data, z * p.outstep + i, (a * b / (afpvec4(1.0) + exp(-a))));
})";

// One workgroup is one window of one head, one invocation one token.
const char attention_shader[] = R"(#version 450
layout(constant_id = 0) const int packs = 8;
layout(binding = 0) readonly buffer source { sfpvec4 source_data[]; };
layout(binding = 1) writeonly buffer target { sfpvec4 target_data[]; };
layout(binding = 2) readonly buffer gamma { sfpvec4 gamma_data[]; };
)" PUSH R"(
shared lfpvec4 keys[64 * packs];
shared lfpvec4 values[64 * packs];
const vec4 frequency0 = vec4(1.0, 0.31622777, 0.1, 0.031622777);
void turn(inout afpvec4 v[packs], int first, float position) {
    // Channels of one axis: packs / 2 vectors, the second half of them turned against the first.
    const int half_ = packs / 4;
    for (int j = 0; j < half_; j++) {
        // exponents run over 0 .. packs - 1 lanes of this half
        const vec4 angle = position * pow(vec4(10000.0), -(vec4(0, 1, 2, 3) + float(j * 4)) / float(half_ * 4));
        const afpvec4 c = afpvec4(cos(angle)), s = afpvec4(sin(angle));
        const afpvec4 a = v[first + j], b = v[first + half_ + j];
        v[first + j] = a * c - b * s;
        v[first + half_ + j] = b * c + a * s;
    }
}
void prepare(inout afpvec4 v[packs], int offset, ivec2 position) {
    float sum = 0.0;
    for (int j = 0; j < packs; j++) sum += dot(vec4(v[j]), vec4(v[j]));
    const float scale = inversesqrt(sum / float(packs * 4) + 1.1920929e-7);
    for (int j = 0; j < packs; j++) v[j] = afpvec4(vec4(v[j]) * scale) * buffer_ld4(gamma_data, offset + j);
    turn(v, 0, float(position.y));
    turn(v, packs / 2, float(position.x));
}
void main() {
    const ivec2 local = ivec2(gl_LocalInvocationID.xy);
    const ivec2 origin = ivec2(gl_WorkGroupID.xy) * 8 - p.extra, at = origin + local;
    const int head = int(gl_WorkGroupID.z) * packs, me = int(gl_LocalInvocationIndex) * packs;
    const bool inside = all(greaterThanEqual(at, ivec2(0))) && at.x < p.w && at.y < p.h;
    afpvec4 query[packs];
    if (inside) {
        const int i = at.y * p.w + at.x;
        afpvec4 key[packs];
        for (int j = 0; j < packs; j++) {
            query[j] = buffer_ld4(source_data, (head + j) * p.step + i);
            key[j] = buffer_ld4(source_data, (p.c + head + j) * p.step + i);
            values[me + j] = buffer_sm4(source_data, (2 * p.c + head + j) * p.step + i);
        }
        prepare(query, 0, local);
        prepare(key, packs, local);
        for (int j = 0; j < packs; j++) keys[me + j] = afp2lfpvec4(key[j]);
    }
    barrier();
    if (!inside) return;
    float score[64];
    float top = -1e9;
    const float scale = inversesqrt(float(packs * 4));
    const ivec2 first = max(-origin, ivec2(0)), last = min(ivec2(p.w, p.h) - origin, ivec2(8));
    for (int y = first.y; y < last.y; y++) for (int x = first.x; x < last.x; x++) {
        const int t = y * 8 + x;
        afp sum = afp(0.0);
        for (int j = 0; j < packs; j++) sum += dot(query[j], lfp2afpvec4(keys[t * packs + j]));
        score[t] = float(sum) * scale;
        top = max(top, score[t]);
    }
    vec4 result[packs];
    for (int j = 0; j < packs; j++) result[j] = vec4(0.0);
    float total = 0.0;
    for (int y = first.y; y < last.y; y++) for (int x = first.x; x < last.x; x++) {
        const int t = y * 8 + x;
        const float weight = exp(score[t] - top);
        total += weight;
        for (int j = 0; j < packs; j++) result[j] += weight * vec4(lfp2afpvec4(values[t * packs + j]));
    }
    const int i = at.y * p.w + at.x;
    for (int j = 0; j < packs; j++) buffer_st4(target_data, (head + j) * p.outstep + i, afpvec4(result[j] / total));
})";
#endif

class ChannelNorm : public ncnn::Layer {
    int size = 0;
    ncnn::Mat gamma;
#if NCNN_VULKAN
    ncnn::VkMat gamma_gpu;
    Shader shader;
#endif
public:
    ChannelNorm() { one_blob_only = true; support_vulkan = support_vulkan_packing = true; }
    int load_param(const ncnn::ParamDict& pd) override { size = pd.get(0, 0); return 0; }
    int load_model(const ncnn::ModelBin& mb) override { gamma = mb.load(size, 1); return gamma.empty() ? -100 : 0; }
    int forward(const ncnn::Mat& in, ncnn::Mat& out, const ncnn::Option& opt) const override {
        out.create(in.w, in.h, in.c, in.elemsize, opt.blob_allocator);
        if (out.empty()) return -100;
        for (int y = 0; y < in.h; ++y) {
            std::vector<float> sum(in.w);
            for (int c = 0; c < in.c; ++c) {
                const float* v = in.channel(c).row(y);
                for (int x = 0; x < in.w; ++x) sum[x] += v[x] * v[x];
            }
            for (auto& s : sum) s = 1.f / std::sqrt(s / in.c + 1e-5f);
            for (int c = 0; c < in.c; ++c) {
                const float* v = in.channel(c).row(y);
                float* o = out.channel(c).row(y);
                const float g = gamma[c];
                for (int x = 0; x < in.w; ++x) o[x] = v[x] * sum[x] * g;
            }
        }
        return 0;
    }
#if NCNN_VULKAN
    int create_pipeline(const ncnn::Option& opt) override { return opt.use_vulkan_compute ? shader.create(vkdev, norm_shader, opt, 0) : 0; }
    int destroy_pipeline(const ncnn::Option&) override { shader.destroy(); return 0; }
    int upload_model(ncnn::VkTransfer& cmd, const ncnn::Option& opt) override { cmd.record_upload(gamma, gamma_gpu, opt); return 0; }
    int forward(const ncnn::VkMat& in, ncnn::VkMat& out, ncnn::VkCompute& cmd, const ncnn::Option& opt) const override {
        out.create(in.w, in.h, in.c, in.elemsize, in.elempack, opt.blob_vkallocator);
        if (out.empty()) return -100;
        shader.record(cmd, {in, out, gamma_gpu}, in.w, in.h, 1, 0);
        return 0;
    }
#endif
};

/// Silu: x * sigmoid(x). GatedUnit: the first half of the channels so activated, times the second half.
template <bool gated> class Activation : public ncnn::Layer {
#if NCNN_VULKAN
    Shader shader;
#endif
public:
    Activation() { one_blob_only = true; support_vulkan = support_vulkan_packing = true; }
    int forward(const ncnn::Mat& in, ncnn::Mat& out, const ncnn::Option& opt) const override {
        out.create(in.w, in.h, gated ? in.c / 2 : in.c, in.elemsize, opt.blob_allocator);
        if (out.empty()) return -100;
        for (int c = 0; c < out.c; ++c) {
            const float *a = in.channel(c), *b = gated ? (const float*)in.channel(c + out.c) : nullptr;
            float* o = out.channel(c);
            if (gated) for (int i = 0; i < in.w * in.h; ++i) o[i] = a[i] * b[i] / (1.f + std::exp(-a[i]));
            else for (int i = 0; i < in.w * in.h; ++i) o[i] = a[i] / (1.f + std::exp(-a[i]));
        }
        return 0;
    }
#if NCNN_VULKAN
    int create_pipeline(const ncnn::Option& opt) override { return opt.use_vulkan_compute ? shader.create(vkdev, gated ? gate_shader : silu_shader, opt, 0) : 0; }
    int destroy_pipeline(const ncnn::Option&) override { shader.destroy(); return 0; }
    int forward(const ncnn::VkMat& in, ncnn::VkMat& out, ncnn::VkCompute& cmd, const ncnn::Option& opt) const override {
        out.create(in.w, in.h, gated ? in.c / 2 : in.c, in.elemsize, in.elempack, opt.blob_vkallocator);
        if (out.empty()) return -100;
        shader.record(cmd, {in, out}, in.w, in.h, out.c, 0);
        return 0;
    }
#endif
};
using Silu = Activation<false>;
using GatedUnit = Activation<true>;

class WindowAttention : public ncnn::Layer {
    int head = 0, shift = 0;
    ncnn::Mat gamma; // for the queries, then for the keys
#if NCNN_VULKAN
    ncnn::VkMat gamma_gpu;
    Shader shader;
#endif
    // tokens x head: root mean square normalised, scaled, turned by the position in the window
    void prepare(float (*v)[max_head], const float* scale) const {
        const int half = head / 4;
        for (int t = 0; t < tokens; ++t) {
            float sum = 0;
            for (int d = 0; d < head; ++d) sum += v[t][d] * v[t][d];
            sum = 1.f / std::sqrt(sum / head + 1.1920929e-7f);
            for (int d = 0; d < head; ++d) v[t][d] *= sum * scale[d];
            for (int axis = 0; axis < 2; ++axis) {
                float *a = v[t] + axis * half * 2, *b = a + half;
                const float* c = turns[axis ? t % window : t / window];
                for (int d = 0; d < half; ++d) {
                    const float x = a[d], y = b[d];
                    a[d] = x * c[d] - y * c[half + d];
                    b[d] = y * c[d] + x * c[half + d];
                }
            }
        }
    }
    float turns[window][max_head / 2];
public:
    WindowAttention() { one_blob_only = true; support_vulkan = support_vulkan_packing = true; }
    int load_param(const ncnn::ParamDict& pd) override {
        head = pd.get(0, 32); shift = pd.get(2, 0);
        if (pd.get(1, window) != window || head % 16 || head > max_head) return -1;
        const int half = head / 4;
        for (int p = 0; p < window; ++p) for (int d = 0; d < half; ++d) {
            const double angle = p * std::pow(10000.0, -double(d) / half);
            turns[p][d] = float(std::cos(angle)); turns[p][half + d] = float(std::sin(angle));
        }
        return 0;
    }
    int load_model(const ncnn::ModelBin& mb) override {
        const ncnn::Mat q = mb.load(head, 1), k = mb.load(head, 1);
        if (q.empty() || k.empty()) return -100;
        gamma.create(head * 2);
        std::copy_n((const float*)q, head, (float*)gamma);
        std::copy_n((const float*)k, head, (float*)gamma + head);
        return 0;
    }
    int forward(const ncnn::Mat& in, ncnn::Mat& out, const ncnn::Option& opt) const override {
        const int c = in.c / 3, columns = (in.w + 2 * shift) / window, rows = (in.h + 2 * shift) / window;
        if (in.w % window || in.h % window || c % head) return -1;
        out.create(in.w, in.h, c, in.elemsize, opt.blob_allocator);
        if (out.empty()) return -100;
        for (int job = 0; job < rows * columns; ++job) {
            const int left = job % columns * window - shift, top = job / columns * window - shift;
            const int x0 = std::max(0, -left), x1 = std::min(window, in.w - left), y0 = std::max(0, -top), y1 = std::min(window, in.h - top);
            alignas(64) float q[tokens][max_head], k[tokens][max_head], v[tokens][max_head], kt[max_head][tokens], sum[max_head];
            for (int h = 0; h < c; h += head) {
                std::memset(q, 0, sizeof q); std::memset(k, 0, sizeof k); std::memset(v, 0, sizeof v);
                for (int d = 0; d < head; ++d) for (int y = y0; y < y1; ++y) {
                    const float *a = in.channel(h + d).row(top + y) + left, *b = in.channel(c + h + d).row(top + y) + left, *e = in.channel(2 * c + h + d).row(top + y) + left;
                    for (int x = x0; x < x1; ++x) { const int t = y * window + x; q[t][d] = a[x]; k[t][d] = b[x]; v[t][d] = e[x]; }
                }
                prepare(q, gamma);
                prepare(k, (const float*)gamma + head);
                for (int t = 0; t < tokens; ++t) for (int d = 0; d < head; ++d) kt[d][t] = k[t][d];
                const float scale = 1.f / std::sqrt(float(head));
                for (int y = y0; y < y1; ++y) for (int x = x0; x < x1; ++x) {
                    const float* mine = q[y * window + x];
                    alignas(64) float score[tokens] = {};
                    for (int d = 0; d < head; ++d) { const float s = mine[d] * scale; for (int t = 0; t < tokens; ++t) score[t] += s * kt[d][t]; }
                    if (x1 - x0 < window || y1 - y0 < window)
                        for (int t = 0; t < tokens; ++t) if (t % window < x0 || t % window >= x1 || t / window < y0 || t / window >= y1) score[t] = -1e9f;
                    float best = score[0], total = 0;
                    for (int t = 1; t < tokens; ++t) best = std::max(best, score[t]);
                    std::fill_n(sum, head, 0.f);
                    for (int t = 0; t < tokens; ++t) {
                        const float s = score[t] - best;
                        if (s < -20.f) continue;
                        const float weight = std::exp(s);
                        total += weight;
                        for (int d = 0; d < head; ++d) sum[d] += weight * v[t][d];
                    }
                    for (int d = 0; d < head; ++d) out.channel(h + d).row(top + y)[left + x] = sum[d] / total;
                }
            }
        }
        return 0;
    }
#if NCNN_VULKAN
    int create_pipeline(const ncnn::Option& opt) override { return opt.use_vulkan_compute ? shader.create(vkdev, attention_shader, opt, head / 4) : 0; }
    int destroy_pipeline(const ncnn::Option&) override { shader.destroy(); return 0; }
    int upload_model(ncnn::VkTransfer& cmd, const ncnn::Option& opt) override { cmd.record_upload(gamma, gamma_gpu, opt); return 0; }
    int forward(const ncnn::VkMat& in, ncnn::VkMat& out, ncnn::VkCompute& cmd, const ncnn::Option& opt) const override {
        if (in.w % window || in.h % window || in.elempack != 4) return -1;
        out.create(in.w, in.h, in.c / 3, in.elemsize, in.elempack, opt.blob_vkallocator);
        if (out.empty()) return -100;
        shader.record(cmd, {in, out, gamma_gpu}, in.w + 2 * shift, in.h + 2 * shift, out.c * 4 / head, shift);
        return 0;
    }
#endif
};

DEFINE_LAYER_CREATOR(ChannelNorm)
DEFINE_LAYER_CREATOR(Silu)
DEFINE_LAYER_CREATOR(GatedUnit)
DEFINE_LAYER_CREATOR(WindowAttention)
} // namespace

void register_layers(ncnn::Net& net) {
    net.register_custom_layer("ChannelNorm", ChannelNorm_layer_creator);
    net.register_custom_layer("Silu", Silu_layer_creator);
    net.register_custom_layer("GatedUnit", GatedUnit_layer_creator);
    net.register_custom_layer("WindowAttention", WindowAttention_layer_creator);
}
