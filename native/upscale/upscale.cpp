#include "upscaler.hpp"
#include "layers.hpp"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cpu.h>
#include <cstring>
#include <exception>
#include <filesystem>
#include <fstream>
#include <pipelinecache.h>
#include <thread>
#include <vector>

namespace {
thread_local std::string last_error;

// ncnn keeps one Vulkan instance per process. It goes with the last upscaler.
std::mutex instance_lock;
int instances = 0;

std::filesystem::path utf8(const std::string& text) { return std::filesystem::path(reinterpret_cast<const char8_t*>(text.c_str())); }

struct Image {
    int w = 0, h = 0;
    std::vector<uint8_t> data;
    Image() = default;
    Image(int w, int h) : w(w), h(h), data(size_t(w) * h * 4) {}
    uint8_t* at(int x, int y) { return data.data() + (size_t(y) * w + x) * 4; }
    const uint8_t* at(int x, int y) const { return data.data() + (size_t(y) * w + x) * 4; }
};

struct View { const uint8_t* data; int w, h; ptrdiff_t stride; const uint8_t* at(int x, int y) const { return data + stride * y + size_t(x) * 4; } };

uint8_t byte(float v) { return uint8_t(std::clamp(v, 0.f, 1.f) * 255.f + .5f); }

// Straight colour with something sensible below transparent and barely visible texels, so that the network sees no edge
// between the picture and whatever colour the exporter left there. Averages of ever larger blocks fill what is missing.
void fill(Image& image, bool premultiplied, int threads) {
    struct Level { int w, h; std::vector<float> v; };
    std::vector<Level> levels;
    const int w = image.w, h = image.h;
    // An 8-bit premultiplied colour is coarse where little is covered, a straight one is exact.
    const float trust = premultiplied ? 4.f / 255.f : 16.f / 255.f;
    const auto load = [&](int x, int y, float* out) {
        const uint8_t* p = image.at(x, y);
        const float a = p[3], k = premultiplied ? 1.f : a / 255.f;
        for (int i = 0; i < 3; ++i) out[i] = std::min(a, p[i] * k);
        out[3] = a;
    };
    for (int lw = w, lh = h; lw > 1 || lh > 1;) {
        const int pw = lw, ph = lh;
        lw = (lw + 1) / 2; lh = (lh + 1) / 2;
        Level level{lw, lh, std::vector<float>(size_t(lw) * lh * 4)};
        const Level* below = levels.empty() ? nullptr : &levels.back();
        parallel(lw * lh > 65536 ? threads : 1, lh, [&](int y) {
            for (int x = 0; x < lw; ++x) {
                float sum[4] = {};
                for (int j = 0; j < 2; ++j) for (int i = 0; i < 2; ++i) {
                    const int sx = std::min(2 * x + i, pw - 1), sy = std::min(2 * y + j, ph - 1);
                    float c[4];
                    if (below) std::copy_n(below->v.data() + (size_t(sy) * pw + sx) * 4, 4, c); else load(sx, sy, c);
                    for (int k = 0; k < 4; ++k) sum[k] += c[k];
                }
                std::copy_n(sum, 4, level.v.data() + (size_t(y) * lw + x) * 4);
            }
        });
        levels.push_back(std::move(level));
    }
    // Between four cells of a level, 9 to 3 to 3 to 1: no blocks for the network to take for compression.
    const auto sample = [](const Level& level, int x, int y, float* out) {
        const int cx = x / 2, cy = y / 2, nx = std::clamp(cx + (x & 1) * 2 - 1, 0, level.w - 1), ny = std::clamp(cy + (y & 1) * 2 - 1, 0, level.h - 1);
        const auto at = [&](int i, int j) { return level.v.data() + (size_t(j) * level.w + i) * 4; };
        const float *a = at(cx, cy), *b = at(nx, cy), *c = at(cx, ny), *d = at(nx, ny);
        for (int k = 0; k < 3; ++k) out[k] = (9 * a[k] + 3 * (b[k] + c[k]) + d[k]) * (1.f / 16);
    };
    // Top down: weights become 1 as each level takes the rest from the one above.
    for (int l = int(levels.size()) - 1; l >= 0; --l) {
        Level& level = levels[l];
        const Level* above = l + 1 < int(levels.size()) ? &levels[l + 1] : nullptr;
        parallel(level.w * level.h > 65536 ? threads : 1, level.h, [&](int y) {
            for (int x = 0; x < level.w; ++x) {
                float* v = level.v.data() + (size_t(y) * level.w + x) * 4;
                const float t = std::min(1.f, v[3] * (1.f / 255.f));
                float up[3] = {};
                if (above && t < 1) sample(*above, x, y, up);
                for (int k = 0; k < 3; ++k) {
                    const float own = v[3] > 0 ? v[k] / v[3] : 0.f;
                    v[k] = own * t + (above ? up[k] : own) * (1 - t);
                }
            }
        });
    }
    if (levels.empty()) return;
    const Level& top = levels[0];
    parallel(w * h > 65536 ? threads : 1, h, [&](int y) {
        for (int x = 0; x < w; ++x) {
            uint8_t* p = image.at(x, y);
            const float a = p[3], t = std::min(1.f, a * trust);
            if (a == 255) continue;
            float up[3];
            sample(top, x, y, up);
            for (int k = 0; k < 3; ++k) {
                const float own = a > 0 ? (premultiplied ? std::min(1.f, p[k] / a) : p[k] / 255.f) : 0.f;
                p[k] = byte(own * t + up[k] * (1 - t));
            }
        }
    });
}

struct Piece { ark_rect from; int x, y; }; // a region and where it lies on the sheet

struct Pass {
    ark_upscaler& engine;
    int mode, alpha; // alpha: as in ark_job, or -1 when everything is opaque
    std::function<void()> tick; // after each tile
};

void infer(ark_upscaler& engine, Network& net, const float* in, int side, int channels, float* out) {
    const int plane = side * side;
    const int count = net.stack ? 1 : channels;
    ncnn::Mat input(side, net.stack ? side * channels : side, count);
    if (input.empty()) throw Failure{"Out of memory"};
    if (net.stack) std::copy_n(in, size_t(plane) * channels, (float*)input);
    else for (int c = 0; c < channels; ++c) std::copy_n(in + size_t(plane) * c, plane, (float*)input.channel(c));
    ncnn::Mat result;
    int failed;
    {
        std::unique_lock lock(engine.gpu, std::defer_lock);
        if (net.gpu) lock.lock();
        auto run = net.net.create_extractor();
        run.input("in0", input);
        failed = run.extract("out0", result);
    }
    if (failed || result.empty() || result.w != side * 2) throw Failure{"The network did not run: out of memory, or the graphics device was lost"};
    if (net.stack) std::copy_n((const float*)result, size_t(plane) * 4 * channels, out);
    else for (int c = 0; c < channels; ++c) std::copy_n((const float*)result.channel(c), plane * 4, out + size_t(plane) * 4 * c);
}

// Spreads the error e of a texel over its four halves, between neighbours. x and y count output texels.
float spread(const float* e, int stride, int x, int y) {
    const int i = (y >> 1) * stride + (x >> 1), dx = (x & 1) * 2 - 1, dy = ((y & 1) * 2 - 1) * stride;
    return (9 * e[i] + 3 * (e[i + dx] + e[i + dy]) + e[i + dx + dy]) * (1.f / 16);
}

/// Enlarges the sheet (straight, filled colour) into out. source holds the texels as they were given.
///
/// Coverage: the quality network sees the tile over black and over white. The difference of the two answers is the
/// coverage, and colour and coverage agree at every contour. The fast network enlarges coverage as a fourth channel.
void enlarge(const Pass& pass, const Image& sheet, const View& source, uint8_t* out, ptrdiff_t out_stride) {
    auto& engine = pass.engine;
    Network& net = engine.network(pass.mode);
    const int size = engine.tile(net), margin = net.margin, side = size + 2 * margin;
    const int columns = (sheet.w + size - 1) / size, rows = (sheet.h + size - 1) / size;
    parallel(net.gpu ? std::min(3, engine.threads) : engine.threads, columns * rows, [&](int index) {
        const int left = index % columns * size, top = index / columns * size;
        const int w = std::min(size, sheet.w - left), h = std::min(size, sheet.h - top);
        const int wide = side * 2;
        const size_t plane = size_t(side) * side, large = plane * 4;
        std::vector<float> in(plane * 4);
        bool clear = pass.alpha >= 0 && pass.alpha != ARK_IGNORE_ALPHA, solid = true;
        for (int y = 0; y < side; ++y) for (int x = 0; x < side; ++x) {
            const uint8_t* p = sheet.at(std::clamp(left + x - margin, 0, sheet.w - 1), std::clamp(top + y - margin, 0, sheet.h - 1));
            for (int c = 0; c < 4; ++c) in[plane * c + size_t(y) * side + x] = p[c] * (1.f / 255);
            clear = clear && !p[3];
            solid = solid && p[3] == 255;
        }
        const bool translucent = !clear && !solid && pass.alpha >= 0 && pass.alpha != ARK_IGNORE_ALPHA;
        const float* al = in.data() + plane * 3;
        std::vector<float> hi(large * 4), light, under; // colour over black and coverage, colour over white, colour below transparent texels
        float* a = hi.data() + large * 3;
        // Two texels around the centre are carried along for the neighbourhood tests.
        const int x0 = margin - 2, y0 = margin - 2, x1 = margin + w + 2, y1 = margin + h + 2;
        std::vector<float> error(plane);
        const auto mean = [&](const float* v, int x, int y) { v += size_t(2 * y) * wide + 2 * x; return (v[0] + v[1] + v[wide] + v[wide + 1]) * .25f; };
        // A plane of the answer, averaged back over each texel, has to give what was asked: no drift of tones.
        const auto match = [&](float* v, const float* texels) {
            for (int y = y0 - 1; y < y1 + 1; ++y) for (int x = x0 - 1; x < x1 + 1; ++x) {
                for (int j = 0; j < 2; ++j) for (int i = 0; i < 2; ++i) { float& t = v[size_t(2 * y + j) * wide + 2 * x + i]; t = std::clamp(t, 0.f, 1.f); }
                error[y * side + x] = texels[y * side + x] - mean(v, x, y);
            }
            for (int y = 2 * y0; y < 2 * y1; ++y) for (int x = 2 * x0; x < 2 * x1; ++x) { float& t = v[size_t(y) * wide + x]; t = std::clamp(t + spread(error.data(), side, x, y), 0.f, 1.f); }
        };
        const auto smooth = [&](std::vector<float>& to) { // the given colours without a network
            to.resize(large * 4);
            for (int c = 0; c < 3; ++c) for (int y = 2; y < wide - 2; ++y) for (int x = 2; x < wide - 2; ++x) to[large * c + size_t(y) * wide + x] = spread(in.data() + plane * c, side, x, y);
        };
        if (clear) smooth(hi);
        else if (!translucent) {
            infer(engine, net, in.data(), side, 3, hi.data());
            for (int c = 0; c < 3; ++c) match(hi.data() + large * c, in.data() + plane * c);
        }
        else if (net.stack) {
            infer(engine, net, in.data(), side, 4, hi.data());
            for (int c = 0; c < 3; ++c) match(hi.data() + large * c, in.data() + plane * c);
            if (pass.alpha == ARK_STRAIGHT) under = hi;
        } else {
            std::vector<float> over(plane * 3);
            light.resize(large * 3);
            for (int c = 0; c < 3; ++c) for (size_t i = 0; i < plane; ++i) over[plane * c + i] = in[plane * c + i] * al[i];
            infer(engine, net, over.data(), side, 3, hi.data());
            for (int c = 0; c < 3; ++c) match(hi.data() + large * c, over.data() + plane * c);
            for (int c = 0; c < 3; ++c) for (size_t i = 0; i < plane; ++i) over[plane * c + i] += 1 - al[i];
            infer(engine, net, over.data(), side, 3, light.data());
            for (int c = 0; c < 3; ++c) match(light.data() + large * c, over.data() + plane * c);
            for (size_t i = 0; i < large; ++i) a[i] = 1 - (light[i] + light[large + i] + light[large * 2 + i] - hi[i] - hi[large + i] - hi[large * 2 + i]) * (1.f / 3);
            if (pass.alpha == ARK_STRAIGHT) smooth(under);
        }
        if (translucent) {
            if (net.stack) match(a, al);
            // Coverage stays between the texel and its neighbours, so solid and empty areas keep their exact values.
            for (int y = margin; y < margin + h; ++y) for (int x = margin; x < margin + w; ++x) {
                float lo = 1, up = 0;
                for (int j = -1; j <= 1; ++j) for (int i = -1; i <= 1; ++i) { const float v = al[(y + j) * side + x + i]; lo = std::min(lo, v); up = std::max(up, v); }
                for (int j = 0; j < 2; ++j) for (int i = 0; i < 2; ++i) {
                    const size_t k = size_t(2 * y + j) * wide + 2 * x + i;
                    a[k] = std::clamp(a[k], lo, up);
                    for (int c = 0; c < 3; ++c) {
                        float& v = hi[large * c + k];
                        v = std::clamp(net.stack ? v * a[k] : (v + light[large * c + k] - 1 + a[k]) * .5f, 0.f, a[k]);
                    }
                }
            }
        }
        for (int y = 0; y < 2 * h; ++y) {
            uint8_t* o = out + out_stride * (2 * top + y) + size_t(left) * 8;
            for (int x = 0; x < 2 * w; ++x, o += 4) {
                const size_t i = size_t(y + 2 * margin) * wide + x + 2 * margin;
                const float cover = translucent ? a[i] : clear ? 0.f : 1.f;
                o[3] = pass.alpha == ARK_IGNORE_ALPHA ? source.at(left + x / 2, top + y / 2)[3] : byte(cover);
                for (int c = 0; c < 3; ++c) {
                    const float v = hi[large * c + i];
                    if (pass.alpha == ARK_PREMULTIPLIED) o[c] = clear ? 0 : std::min(o[3], byte(v));
                    else if (!translucent) o[c] = byte(v);
                    else { // little coverage says little about the colour
                        const float t = std::min(1.f, cover * 8);
                        o[c] = byte(cover > 0 ? std::min(1.f, v / cover) * t + under[large * c + i] * (1 - t) : under[large * c + i]);
                    }
                }
            }
        }
        pass.tick();
    });
}

// Places the regions on a sheet of their own, margin texels apart from each other.
Image arrange(std::vector<Piece>& pieces, const View& source, int margin, bool premultiplied, int threads) {
    std::sort(pieces.begin(), pieces.end(), [](const Piece& a, const Piece& b) { return a.from.height != b.from.height ? a.from.height > b.from.height : a.from.width > b.from.width; });
    double area = 0;
    int width = 0;
    for (auto& p : pieces) {
        area += double(p.from.width + 2 * margin) * (p.from.height + 2 * margin);
        width = std::max(width, p.from.width + 2 * margin);
    }
    width = std::max(width, int(std::sqrt(area * 1.05)) + 1);
    int x = 0, y = 0, row = 0;
    for (auto& p : pieces) {
        const int w = p.from.width + 2 * margin, h = p.from.height + 2 * margin;
        if (x + w > width) { x = 0; y += row; row = 0; }
        p.x = x + margin; p.y = y + margin;
        x += w; row = std::max(row, h);
    }
    Image sheet(width, y + row);
    parallel(threads, int(pieces.size()), [&](int i) {
        const Piece& p = pieces[i];
        Image part(p.from.width + 2 * margin, p.from.height + 2 * margin);
        for (int j = 0; j < p.from.height; ++j) std::memcpy(part.at(margin, margin + j), source.at(p.from.x, p.from.y + j), size_t(p.from.width) * 4);
        fill(part, premultiplied, 1);
        for (int j = 0; j < part.h; ++j) std::memcpy(sheet.at(p.x - margin, p.y - margin + j), part.at(0, j), size_t(part.w) * 4);
    });
    return sheet;
}

struct Step { View in; uint8_t* out; ptrdiff_t out_stride; std::vector<ark_rect> regions; };

// What lies outside every region is only worth a pass of its own when something is visible there.
bool uncovered(const View& in, const std::vector<ark_rect>& regions, std::vector<uint8_t>& taken) {
    taken.assign(size_t(in.w) * in.h, 0);
    for (auto& r : regions) for (int y = r.y; y < r.y + r.height; ++y) std::memset(taken.data() + size_t(y) * in.w + r.x, 1, r.width);
    for (int y = 0; y < in.h; ++y) for (int x = 0; x < in.w; ++x) if (!taken[size_t(y) * in.w + x] && in.at(x, y)[3]) return true;
    return false;
}

int tiles(const ark_upscaler& engine, const Network& net, int w, int h) {
    const int size = engine.tile(net);
    return ((w + size - 1) / size) * ((h + size - 1) / size);
}

void twice(ark_upscaler& engine, const ark_job& job, const Step& step, int from, int to) {
    const View& in = step.in;
    int alpha = job.alpha;
    if (alpha != ARK_IGNORE_ALPHA) {
        bool opaque = true;
        for (int y = 0; y < in.h && opaque; ++y) for (int x = 0; x < in.w; ++x) if (in.at(x, y)[3] != 255) { opaque = false; break; }
        if (opaque) alpha = -1;
    }
    const bool premultiplied = alpha == ARK_PREMULTIPLIED, translucent = alpha == ARK_STRAIGHT || premultiplied;
    std::vector<uint8_t> taken;
    std::vector<Piece> pieces;
    for (auto& r : step.regions) pieces.push_back({r, 0, 0});
    const bool whole = pieces.empty() || !translucent || uncovered(in, step.regions, taken);
    if (!translucent) pieces.clear(); // an opaque page has no gaps to keep apart
    constexpr int gap = 8;
    Image sheet, page;
    if (!pieces.empty()) sheet = arrange(pieces, in, gap, premultiplied, engine.threads);
    if (whole) {
        page = Image(in.w, in.h);
        for (int y = 0; y < in.h; ++y) std::memcpy(page.at(0, y), in.at(0, y), size_t(in.w) * 4);
        if (translucent) fill(page, premultiplied, engine.threads);
    }
    Network& net = engine.network(job.mode);
    const int total = (whole ? tiles(engine, net, in.w, in.h) : 0) + (pieces.empty() ? 0 : tiles(engine, net, sheet.w, sheet.h));
    std::mutex reporting;
    int done = 0;
    const Pass pass{engine, job.mode, alpha, [&] {
        std::lock_guard lock(reporting);
        ++done;
        if (job.progress && job.progress(job.user, from + done * (to - from) / total, 100)) throw Cancelled{};
    }};
    if (whole) enlarge(pass, page, in, step.out, step.out_stride);
    else for (int y = 0; y < 2 * in.h; ++y) std::memset(step.out + step.out_stride * y, 0, size_t(in.w) * 8);
    if (pieces.empty()) return;
    page = {};
    Image large(sheet.w * 2, sheet.h * 2);
    enlarge(pass, sheet, {}, large.data.data(), ptrdiff_t(large.w) * 4);
    if (!premultiplied) // Straight pages are sampled across the edge of a region: continue its colour a little.
        for (auto& p : pieces) for (int y = -2; y < p.from.height + 2; ++y) for (int x = -2; x < p.from.width + 2; ++x) {
            const int px = p.from.x + x, py = p.from.y + y;
            if (px < 0 || py < 0 || px >= in.w || py >= in.h || taken.empty() || taken[size_t(py) * in.w + px]) continue;
            for (int j = 0; j < 2; ++j) for (int i = 0; i < 2; ++i) std::memcpy(step.out + step.out_stride * (2 * py + j) + size_t(2 * px + i) * 4, large.at(2 * (p.x + x) + i, 2 * (p.y + y) + j), 3);
        }
    for (auto& p : pieces) for (int y = 0; y < 2 * p.from.height; ++y)
        std::memcpy(step.out + step.out_stride * (2 * p.from.y + y) + size_t(p.from.x) * 8, large.at(2 * p.x, 2 * p.y + y), size_t(p.from.width) * 8);
}
} // namespace

int guarded(const std::function<void()>& action) {
    try { action(); return ARK_OK; }
    catch (const Failure& e) { last_error = e.text; }
    catch (const Cancelled&) { last_error = "Cancelled"; return ARK_CANCELLED; }
    catch (const std::bad_alloc&) { last_error = "Out of memory"; }
    catch (const std::exception& e) { last_error = e.what(); }
    return ARK_FAILED;
}

void parallel(int threads, int count, const std::function<void(int)>& body) {
    threads = std::min(threads, count);
    if (threads <= 1) { for (int i = 0; i < count; ++i) body(i); return; }
    std::atomic<int> next{0};
    std::exception_ptr failure;
    std::mutex lock;
    const auto work = [&] {
        for (int i; (i = next++) < count;) {
            try { body(i); }
            catch (...) { std::lock_guard held(lock); if (!failure) failure = std::current_exception(); next = count; }
        }
    };
    std::vector<std::thread> pool;
    for (int i = 1; i < threads; ++i) pool.emplace_back(work);
    work();
    for (auto& t : pool) t.join();
    if (failure) std::rethrow_exception(failure);
}

namespace {
std::unique_ptr<Network> load(const std::string& models, int mode, const ncnn::Option& option, ncnn::VulkanDevice* device) {
    auto net = std::make_unique<Network>();
    net->gpu = device != nullptr;
    net->net.opt = option;
    net->net.opt.use_vulkan_compute = net->gpu;
    if (device) net->net.set_vulkan_device(device);
    register_layers(net->net);
    const std::string name = mode == ARK_QUALITY ? "swin_unet_v3_art_noise0_2x" : "artcnn_c4f32_2x";
    // The fast network sees 7 texels far. The other one sees further, but 32 leave no seam: between tiles of 128 and 256
    // texels 0.04% of the values differ by more than one step of 255.
    net->margin = mode == ARK_QUALITY ? 32 : 10;
    net->stack = mode == ARK_FAST;
    const auto open = [&](const char* ending) {
        const auto file = utf8(models) / (name + ending);
#ifdef _WIN32
        return std::unique_ptr<FILE, int (*)(FILE*)>(_wfopen(file.c_str(), L"rb"), fclose);
#else
        return std::unique_ptr<FILE, int (*)(FILE*)>(fopen(file.c_str(), "rb"), fclose);
#endif
    };
    const auto text = open(".param"), data = open(".bin");
    if (!text || !data) throw Failure{"Missing model " + name};
    if (net->net.load_param(text.get()) || net->net.load_model(data.get())) throw Failure{"Could not load model " + name};
    return net;
}

// Drivers, above all those of phones, can run a shader and be wrong. A pattern that repeats every 32 texels has to come
// out the same in every repetition of a tile of full size, and the same as on the processor.
bool trustworthy(ark_upscaler& engine, int mode, Network& net) {
    constexpr int period = 32;
    const int channels = net.stack ? 4 : 3, side = engine.tile(net) + 2 * net.margin, small = period * 3;
    const auto picture = [&](int size) {
        std::vector<float> v(size_t(size) * size * channels);
        for (int c = 0; c < channels; ++c) for (int y = 0; y < size; ++y) for (int x = 0; x < size; ++x) {
            const int px = x % period, py = y % period, disc = (px - 18) * (px - 18) + (py - 12) * (py - 12);
            v[(size_t(c) * size + y) * size + x] = disc < 40 ? .1f + .2f * c : px + py == 28 + c ? 1.f : .25f + .5f * px / period + .05f * c;
        }
        return v;
    };
    try {
        const auto reference = load(engine.models, mode, engine.option, nullptr);
        std::vector<float> expected(size_t(small) * small * channels * 4), actual(size_t(side) * side * channels * 4);
        infer(engine, *reference, picture(small).data(), small, channels, expected.data());
        infer(engine, net, picture(side).data(), side, channels, actual.data());
        for (int c = 0; c < channels; ++c) for (int y = 2 * net.margin; y < 2 * (side - net.margin); ++y) for (int x = 2 * net.margin; x < 2 * (side - net.margin); ++x) {
            const float want = expected[(size_t(c) * 2 * small + 2 * period + y % (2 * period)) * 2 * small + 2 * period + x % (2 * period)];
            if (!(std::abs(actual[(size_t(c) * 2 * side + y) * 2 * side + x] - want) < .05f)) return false; // false for NaN as well
        }
        return true;
    } catch (const Failure&) { return false; }
}
} // namespace

Network& ark_upscaler::network(int mode) {
    std::lock_guard lock(loading);
    auto& slot = networks[mode];
    if (slot) return *slot;
    std::unique_ptr<Network> fresh;
    auto careful = option;
    careful.use_fp16_arithmetic = careful.use_fp16_storage = careful.use_cooperative_matrix = false;
    for (const auto* way : {&option, &careful}) {
        if (!device || fresh) break;
        try { fresh = load(models, mode, *way, device); }
        catch (const Failure&) { continue; }
        // What the cache file holds has passed before, on this driver.
        if (way == &option && verified) break;
        if (!trustworthy(*this, mode, *fresh)) fresh.reset();
        else if (way == &careful) cache.clear(); // looked at again next time
    }
    if (!fresh) { fresh = load(models, mode, option, nullptr); cache.clear(); }
    slot = std::move(fresh);
    remember();
    return *slot;
}

int ark_upscaler::tile(const Network& net) const {
    // Working memory per input texel, margins included, measured with the released networks.
    const double bytes = net.stack ? 1200 : net.gpu ? 3400 : 3000;
    const double limit = memory_mb * 1048576.0 / (net.gpu ? 1 : threads);
    const int side = int(std::sqrt(limit / bytes)) - 2 * net.margin;
    // A tile of 256 keeps the device for about a hundredth of a second, so a game running beside it does not stutter.
    // Above 447, ncnn's bilinear interpolation in fp16 loses the position between two texels.
#ifdef __ANDROID__
    const int most = net.gpu ? 128 : 96;
#else
    const int most = 256;
#endif
    return std::clamp(side, 64, most) / 32 * 32;
}

void ark_upscaler::remember() {
    if (!device || cache.empty()) return;
    std::vector<unsigned char> data;
    if (device->get_pipeline_cache()->save_cache(data) || data == compiled) return;
    const auto fresh = utf8(cache + ".new");
    std::error_code ignored;
    std::ofstream(fresh, std::ios::binary).write(reinterpret_cast<const char*>(data.data()), std::streamsize(data.size()));
    std::filesystem::rename(fresh, utf8(cache), ignored);
    compiled = std::move(data);
}

ark_upscaler::~ark_upscaler() {
    bc7.reset();
    for (auto& n : networks) n.reset();
    if (device) {
        std::lock_guard lock(instance_lock);
        if (!--instances) ncnn::destroy_gpu_instance();
    }
}

ARK_API ark_upscaler* ark_create(const ark_config* config) {
    std::unique_ptr<ark_upscaler> engine;
    const int result = guarded([&] {
        if (!config || !config->models) throw Failure{"No model folder"};
        engine = std::make_unique<ark_upscaler>();
        engine->models = config->models;
        if (config->cache) engine->cache = config->cache;
        const int cores = ncnn::get_physical_big_cpu_count();
        engine->threads = std::clamp(config->threads > 0 ? config->threads : cores, 1, 64);
        auto& option = engine->option;
        option.num_threads = 1;
        option.use_vulkan_compute = false;
        if (config->device != ARK_DEVICE_CPU) {
            std::lock_guard lock(instance_lock);
            if (!instances) ncnn::create_gpu_instance();
            const int count = ncnn::get_gpu_count(), index = config->device >= 0 ? config->device : count ? ncnn::get_default_gpu_index() : -1;
            // Type 3 is a software device: ncnn's own CPU code is faster.
            const bool usable = index >= 0 && index < count && ncnn::get_gpu_info(index).type() != 3;
            if (usable) engine->device = ncnn::get_gpu_device(index);
            if (engine->device && engine->device->is_valid()) ++instances;
            else { engine->device = nullptr; if (!instances) ncnn::destroy_gpu_instance(); }
            if (!engine->device && config->device >= 0) throw Failure{"This Vulkan device cannot be used"};
        }
        if (engine->device) {
            option.use_vulkan_compute = true;
            option.use_fp16_packed = option.use_fp16_storage = option.use_fp16_arithmetic = true;
            if (std::ifstream file(utf8(engine->cache), std::ios::binary); file) {
                engine->compiled.assign(std::istreambuf_iterator<char>(file), {});
                engine->verified = !engine->compiled.empty() && !engine->device->get_pipeline_cache()->load_cache(engine->compiled);
                if (!engine->verified) engine->compiled.clear(); // from another driver
            }
        }
        const int left = engine->device ? int(engine->device->get_heap_budget()) / 8 : 1536;
        engine->memory_mb = config->memory_mb > 0 ? config->memory_mb : std::clamp(left, 64, 1536);
    });
    return result == ARK_OK ? engine.release() : nullptr;
}

ARK_API void ark_destroy(ark_upscaler* upscaler) { delete upscaler; }

ARK_API int ark_describe(ark_upscaler* engine, ark_info* info) {
    return guarded([&] {
        if (!engine || !info) throw Failure{"Invalid arguments"};
        *info = {};
        const std::string name = engine->device ? engine->device->info.device_name() : "CPU";
        name.copy(info->device, sizeof info->device - 1);
        info->fp16 = engine->device && engine->device->info.support_fp16_arithmetic();
        info->budget_mb = engine->device ? int(engine->device->get_heap_budget()) : 0;
        info->threads = engine->threads;
        for (int i = 0; i < 2; ++i) info->tile[i] = engine->tile(engine->network(i));
        info->vulkan = engine->networks[ARK_QUALITY]->gpu && engine->networks[ARK_FAST]->gpu;
    });
}

ARK_API int ark_upscale(ark_upscaler* engine, const ark_job* job) {
    return guarded([&] {
        if (!engine || !job || !job->input || !job->output || job->width < 1 || job->height < 1 || job->width > 8192 || job->height > 8192
            || (job->scale != 2 && job->scale != 4) || job->mode < 0 || job->mode > 1 || job->alpha < 0 || job->alpha > 2 || job->region_count < 0) throw Failure{"Invalid arguments"};
        const int w = job->width, h = job->height;
        std::vector<ark_rect> regions;
        for (int i = 0; i < job->region_count; ++i) {
            ark_rect r = job->regions[i];
            const int x1 = std::min(w, r.x + r.width), y1 = std::min(h, r.y + r.height);
            r.x = std::max(0, r.x); r.y = std::max(0, r.y); r.width = x1 - r.x; r.height = y1 - r.y;
            if (r.width > 0 && r.height > 0) regions.push_back(r);
        }
        // A region inside another one is part of the same picture.
        std::vector<ark_rect> outer;
        for (size_t i = 0; i < regions.size(); ++i) {
            const auto& a = regions[i];
            bool inside = false;
            for (size_t j = 0; j < regions.size() && !inside; ++j) {
                const auto& b = regions[j];
                const bool same = a.x == b.x && a.y == b.y && a.width == b.width && a.height == b.height;
                inside = i != j && a.x >= b.x && a.y >= b.y && a.x + a.width <= b.x + b.width && a.y + a.height <= b.y + b.height && (!same || j < i);
            }
            if (!inside) outer.push_back(a);
        }
        const View in{job->input, w, h, job->input_stride ? job->input_stride : ptrdiff_t(w) * 4};
        const ptrdiff_t out_stride = job->output_stride ? job->output_stride : ptrdiff_t(w) * job->scale * 4;
        if (job->scale == 2) return twice(*engine, *job, {in, job->output, out_stride, outer}, 0, 100);
        Image middle(w * 2, h * 2);
        twice(*engine, *job, {in, middle.data.data(), ptrdiff_t(middle.w) * 4, outer}, 0, 20);
        for (auto& r : outer) { r.x *= 2; r.y *= 2; r.width *= 2; r.height *= 2; }
        twice(*engine, *job, {{middle.data.data(), middle.w, middle.h, ptrdiff_t(middle.w) * 4}, job->output, out_stride, outer}, 20, 100);
    });
}

ARK_API const char* ark_error(void) { return last_error.c_str(); }
