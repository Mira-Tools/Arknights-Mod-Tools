// BC7 for the offline worker, written from the format description: eight blocks side by side in AVX2.
// Modes 6 and 5 fit most of a painting. Blocks with an error left try the two-part modes, 1 and 3 for
// opaque ones, 7 for the others. The partition is estimated from the spread around each part's line.
//
// This file alone is compiled with /arch:AVX2. It uses no inline function of the standard library that
// another file could share, and nothing in it runs before bc7_supported() was asked.
#include <windows.h>
#include <intrin.h>
#include <immintrin.h>
#include <cstdint>

namespace {
using F = __m256;
using I = __m256i;

inline F operator+(F a, F b) { return _mm256_add_ps(a, b); }
inline F operator-(F a, F b) { return _mm256_sub_ps(a, b); }
inline F operator*(F a, F b) { return _mm256_mul_ps(a, b); }
inline F operator/(F a, F b) { return _mm256_div_ps(a, b); }
inline F operator&(F a, F b) { return _mm256_and_ps(a, b); }
inline F operator|(F a, F b) { return _mm256_or_ps(a, b); }
inline F operator<(F a, F b) { return _mm256_cmp_ps(a, b, _CMP_LT_OQ); }
inline F all(float v) { return _mm256_set1_ps(v); }
inline F none() { return _mm256_setzero_ps(); }
inline F least(F a, F b) { return _mm256_min_ps(a, b); }
inline F most(F a, F b) { return _mm256_max_ps(a, b); }
inline F fma(F a, F b, F c) { return _mm256_fmadd_ps(a, b, c); }
inline F whole(F v) { return _mm256_round_ps(v, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC); }
inline F down(F v) { return _mm256_floor_ps(v); }
/// `yes` where the mask is set.
inline F pick(F no, F yes, F mask) { return _mm256_blendv_ps(no, yes, mask); }
inline F outside(F mask) { return _mm256_xor_ps(mask, _mm256_castsi256_ps(_mm256_set1_epi32(-1))); }
inline F between(F v, float low, float high) { return least(most(v, all(low)), all(high)); }

constexpr uint16_t partitions[64] = {
    0xcccc, 0x8888, 0xeeee, 0xecc8, 0xc880, 0xfeec, 0xfec8, 0xec80, 0xc800, 0xffec, 0xfe80, 0xe800, 0xffe8, 0xff00, 0xfff0, 0xf000,
    0xf710, 0x008e, 0x7100, 0x08ce, 0x008c, 0x7310, 0x3100, 0x8cce, 0x088c, 0x3110, 0x6666, 0x366c, 0x17e8, 0x0ff0, 0x718e, 0x399c,
    0xaaaa, 0xf0f0, 0x5a5a, 0x33cc, 0x3c3c, 0x55aa, 0x9696, 0xa55a, 0x73ce, 0x13c8, 0x324c, 0x3bdc, 0x6996, 0xc33c, 0x9966, 0x0660,
    0x0272, 0x04e4, 0x4e40, 0x2720, 0xc936, 0x936c, 0x39c6, 0x639c, 0x9336, 0x9cc6, 0x817e, 0xe718, 0xccf0, 0x0fcc, 0x7744, 0xee22};
/// The texel of the second part whose index has no top bit.
constexpr uint8_t anchors[64] = {
    15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 2, 8, 2, 2, 8, 8, 15, 2, 8, 2, 2, 8, 8, 2, 2,
    15, 15, 6, 8, 2, 8, 15, 15, 2, 8, 2, 2, 2, 15, 15, 6, 6, 2, 6, 8, 15, 15, 2, 2, 15, 15, 15, 15, 15, 2, 2, 15};

enum class Parity { none, each, shared };
struct Format {
    int bits;       // of an endpoint channel, with its parity bit
    Parity parity;
    int channels;
    int steps;      // values of an index
};
constexpr Format mode1{7, Parity::shared, 3, 8}, mode3{8, Parity::each, 3, 4}, mode5{7, Parity::none, 3, 4},
    mode6{8, Parity::each, 4, 16}, mode7{6, Parity::each, 4, 4};

struct Texels { F at[16][4]; F opaque; };
struct Part { F code[2][4]; F index[16]; F error; };

/// The value of eight bits a code of fewer bits stands for.
inline F widen(F code, int bits) {
    return bits == 8 ? code : code * all(float(1 << (8 - bits))) + down(code * all(1.f / float(1 << (2 * bits - 8))));
}

/// The direction eight sets of texels spread in, from their covariance (upper triangle by rows).
inline void axis(const F c[10], F v[4], int rounds) {
    // Start from the row of the widest channel. It is never at a right angle to the result.
    const F d[4] = {c[0], c[4], c[7], c[9]};
    const F rows[4][4] = {{c[0], c[1], c[2], c[3]}, {c[1], c[4], c[5], c[6]}, {c[2], c[5], c[7], c[8]}, {c[3], c[6], c[8], c[9]}};
    F top = d[0];
    for (int k = 0; k < 4; ++k) v[k] = rows[0][k];
    for (int r = 1; r < 4; ++r) {
        const F wider = top < d[r];
        top = most(top, d[r]);
        for (int k = 0; k < 4; ++k) v[k] = pick(v[k], rows[r][k], wider);
    }
    for (int i = 0; i < rounds; ++i) {
        F peak = all(1e-12f), next[4];
        const F sign = all(-0.f);
        for (int k = 0; k < 4; ++k) peak = most(peak, _mm256_andnot_ps(sign, v[k]));
        const F scale = all(1.f) / peak;
        for (int k = 0; k < 4; ++k) v[k] = v[k] * scale;
        for (int r = 0; r < 4; ++r) next[r] = fma(rows[r][0], v[0], fma(rows[r][1], v[1], fma(rows[r][2], v[2], rows[r][3] * v[3])));
        for (int k = 0; k < 4; ++k) v[k] = next[k];
    }
}

/// Fits a line through the texels of a part and codes it, improving the ends from the chosen indices.
void encode(const Texels& t, const F member[16], const Format& f, int rounds, Part& best) {
    const F one = all(1.f), last = all(float(f.steps - 1)), half = all(float((f.steps - 1) / 2) + 1e-3f), share = one / last;
    F weight[16], count = none(), mean[4];
    for (int i = 0; i < 16; ++i) count = count + (weight[i] = member[i] & one);
    const F each = one / most(count, one);
    for (int k = 0; k < 4; ++k) {
        F sum = none();
        for (int i = 0; i < 16; ++i) sum = fma(weight[i], t.at[i][k], sum);
        mean[k] = sum * each;
    }
    F c[10], v[4];
    for (auto& value : c) value = none();
    for (int i = 0; i < 16; ++i) {
        F d[4];
        for (int k = 0; k < 4; ++k) d[k] = (t.at[i][k] - mean[k]) & member[i];
        if (f.channels == 3) d[3] = none();
        int at = 0;
        for (int a = 0; a < 4; ++a) for (int b = a; b < 4; ++b, ++at) c[at] = fma(d[a], d[b], c[at]);
    }
    axis(c, v, 5);
    const F length = fma(v[0], v[0], fma(v[1], v[1], fma(v[2], v[2], v[3] * v[3])));
    const F unit = one / most(length, all(1e-12f));
    F low = none(), high = none();
    for (int i = 0; i < 16; ++i) {
        F along = none();
        for (int k = 0; k < f.channels; ++k) along = fma(t.at[i][k] - mean[k], v[k], along);
        along = (along * unit) & member[i];
        low = least(low, along);
        high = most(high, along);
    }
    F ends[2][4];
    for (int k = 0; k < 4; ++k) {
        ends[0][k] = between(fma(v[k], low, mean[k]), 0, 255);
        ends[1][k] = between(fma(v[k], high, mean[k]), 0, 255);
    }
    best.error = all(1e30f);
    const float range = float((1 << f.bits) - 1);
    for (int round = 0;; ++round) {
        F code[2][4], value[2][4];
        if (f.parity == Parity::none) {
            for (int e = 0; e < 2; ++e) for (int k = 0; k < f.channels; ++k)
                value[e][k] = widen(code[e][k] = whole(ends[e][k] * all(range / 255.f)), f.bits);
        } else {
            F cost[2][2];
            F trial[2][2][4], shown[2][2][4];
            for (int e = 0; e < 2; ++e) for (int p = 0; p < 2; ++p) {
                F sum = none();
                for (int k = 0; k < f.channels; ++k) {
                    const F half_code = between(whole((ends[e][k] * all(range / 255.f) - all(float(p))) * all(.5f)), 0, float((1 << (f.bits - 1)) - 1));
                    trial[e][p][k] = half_code + half_code + all(float(p));
                    shown[e][p][k] = widen(trial[e][p][k], f.bits);
                    const F off = shown[e][p][k] - ends[e][k];
                    sum = fma(off, off, sum);
                }
                cost[e][p] = sum;
            }
            // An opaque block stays opaque: only the odd code reaches 255.
            const F opaque = f.channels == 4 ? t.opaque : none();
            const F shared = (cost[0][1] + cost[1][1]) < (cost[0][0] + cost[1][0]);
            for (int e = 0; e < 2; ++e) {
                const F odd = (f.parity == Parity::shared ? shared : cost[e][1] < cost[e][0]) | opaque;
                for (int k = 0; k < f.channels; ++k) {
                    code[e][k] = pick(trial[e][0][k], trial[e][1][k], odd);
                    value[e][k] = pick(shown[e][0][k], shown[e][1][k], odd);
                }
            }
        }
        F step[4], span = none(), index[16], part[16], error = none();
        for (int k = 0; k < f.channels; ++k) {
            step[k] = value[1][k] - value[0][k];
            span = fma(step[k], step[k], span);
        }
        const F reach = last / most(span, all(1e-6f));
        for (int i = 0; i < 16; ++i) {
            F along = none();
            for (int k = 0; k < f.channels; ++k) along = fma(t.at[i][k] - value[0][k], step[k], along);
            index[i] = whole(least(most(along * reach, none()), last));
            const F w = down((index[i] * all(64.f) + half) * share);
            part[i] = w * all(1.f / 64.f);
            F sum = none();
            for (int k = 0; k < f.channels; ++k) {
                const F shown = down((value[0][k] * all(64.f) + w * step[k] + all(32.f)) * all(1.f / 64.f));
                sum = fma(shown - t.at[i][k], shown - t.at[i][k], sum);
            }
            error = error + (sum & member[i]);
        }
        const F better = error < best.error;
        best.error = least(error, best.error);
        for (int e = 0; e < 2; ++e) for (int k = 0; k < f.channels; ++k) best.code[e][k] = pick(best.code[e][k], code[e][k], better);
        for (int i = 0; i < 16; ++i) best.index[i] = pick(best.index[i], index[i], better);
        if (round == rounds || !_mm256_movemask_ps(all(.5f) < best.error)) return;
        // The ends that fit these indices best.
        F aa = none(), ab = none(), bb = none(), x[4], y[4];
        for (int k = 0; k < f.channels; ++k) x[k] = y[k] = none();
        for (int i = 0; i < 16; ++i) {
            const F b = part[i] & member[i], a = (one - part[i]) & member[i];
            aa = fma(a, a, aa);
            ab = fma(a, b, ab);
            bb = fma(b, b, bb);
            for (int k = 0; k < f.channels; ++k) {
                x[k] = fma(a, t.at[i][k], x[k]);
                y[k] = fma(b, t.at[i][k], y[k]);
            }
        }
        const F det = aa * bb - ab * ab, solvable = all(1e-3f) < det, scale = one / most(det, all(1e-3f));
        for (int k = 0; k < f.channels; ++k) {
            ends[0][k] = pick(ends[0][k], between((bb * x[k] - ab * y[k]) * scale, 0, 255), solvable);
            ends[1][k] = pick(ends[1][k], between((aa * y[k] - ab * x[k]) * scale, 0, 255), solvable);
        }
    }
}

/// Alpha of mode 5: ends of eight bits, four steps between.
void encodeAlpha(const Texels& t, Part& best) {
    F low = all(255.f), high = none();
    for (int i = 0; i < 16; ++i) { low = least(low, t.at[i][3]); high = most(high, t.at[i][3]); }
    best.code[0][3] = low;
    best.code[1][3] = high;
    const F reach = all(3.f) / most(high - low, all(1.f));
    best.error = none();
    for (int i = 0; i < 16; ++i) {
        best.index[i] = whole((t.at[i][3] - low) * reach);
        const F w = down((best.index[i] * all(64.f) + all(1.001f)) * all(1.f / 3.f));
        const F off = down((low * all(64.f) + w * (high - low) + all(32.f)) * all(1.f / 64.f)) - t.at[i][3];
        best.error = fma(off, off, best.error);
    }
}

/// How far eight sets of texels lie from their best line, from sums around any centre.
inline F spread(const F s[14], F count) {
    F c[10], v[4];
    const F each = all(1.f) / count;
    int at = 0;
    for (int a = 0; a < 4; ++a) for (int b = a; b < 4; ++b, ++at) c[at] = s[4 + at] - s[a] * s[b] * each;
    axis(c, v, 2);
    const F w[4] = {fma(c[0], v[0], fma(c[1], v[1], fma(c[2], v[2], c[3] * v[3]))), fma(c[1], v[0], fma(c[4], v[1], fma(c[5], v[2], c[6] * v[3]))),
        fma(c[2], v[0], fma(c[5], v[1], fma(c[7], v[2], c[8] * v[3]))), fma(c[3], v[0], fma(c[6], v[1], fma(c[8], v[2], c[9] * v[3])))};
    F vv = all(1e-12f), vw = none();
    for (int k = 0; k < 4; ++k) { vv = fma(v[k], v[k], vv); vw = fma(v[k], w[k], vw); }
    return c[0] + c[4] + c[7] + c[9] - vw / vv;
}

/// The partitions whose two parts lie closest to a line each.
void estimate(const Texels& t, F found[], int wanted) {
    F mean[4], m[16][14], total[14], score[4];
    for (int k = 0; k < 4; ++k) {
        F sum = none();
        for (int i = 0; i < 16; ++i) sum = sum + t.at[i][k];
        mean[k] = sum * all(1.f / 16.f);
    }
    for (auto& value : total) value = none();
    for (int i = 0; i < 16; ++i) {
        for (int k = 0; k < 4; ++k) m[i][k] = t.at[i][k] - mean[k];
        int at = 4;
        for (int a = 0; a < 4; ++a) for (int b = a; b < 4; ++b, ++at) m[i][at] = m[i][a] * m[i][b];
        for (int k = 0; k < 14; ++k) total[k] = total[k] + m[i][k];
    }
    for (int n = 0; n < wanted; ++n) { score[n] = all(1e30f); found[n] = none(); }
    for (int p = 0; p < 64; ++p) {
        unsigned bits = partitions[p];
        if (_mm_popcnt_u32(bits) > 8) bits ^= 0xffff;
        const float size = float(_mm_popcnt_u32(bits));
        F one[14], other[14];
        for (auto& value : one) value = none();
        for (; bits; bits &= bits - 1) {
            const F* row = m[_tzcnt_u32(bits)];
            for (int k = 0; k < 14; ++k) one[k] = one[k] + row[k];
        }
        for (int k = 0; k < 14; ++k) other[k] = total[k] - one[k];
        F now = spread(one, all(size)) + spread(other, all(16.f - size)), number = all(float(p));
        for (int n = 0; n < wanted; ++n) {
            const F better = now < score[n];
            const F held = score[n], name = found[n];
            score[n] = pick(held, now, better);
            found[n] = pick(name, number, better);
            now = pick(now, held, better);
            number = pick(number, name, better);
        }
    }
}

struct Bits {
    uint64_t word[2] = {};
    int at = 0;
    void put(unsigned value, int count) {
        word[at >> 6] |= uint64_t(value) << (at & 63);
        if ((at & 63) + count > 64) word[1] |= uint64_t(value) >> (64 - (at & 63));
        at += count;
    }
};

/// One block's share of a Part, as integers.
struct Lane {
    int code[2][4];
    int index[16];
    Lane(const Part& p, int lane, int channels) {
        for (int e = 0; e < 2; ++e) for (int k = 0; k < 4; ++k) code[e][k] = k < channels ? int(reinterpret_cast<const float*>(&p.code[e][k])[lane]) : 0;
        for (int i = 0; i < 16; ++i) index[i] = int(reinterpret_cast<const float*>(&p.index[i])[lane]);
    }
    /// The index at the anchor has no top bit: turn the line around where it needs one.
    void settle(int anchor, int steps) {
        if (index[anchor] < steps / 2) return;
        for (int k = 0; k < 4; ++k) { const int first = code[0][k]; code[0][k] = code[1][k]; code[1][k] = first; }
        for (auto& value : index) value = steps - 1 - value;
    }
};

void writeOne(const Part& part, int lane, uint8_t* out) {
    Lane it(part, lane, 4);
    it.settle(0, 16);
    Bits b;
    b.put(64, 7);
    for (int k = 0; k < 4; ++k) for (int e = 0; e < 2; ++e) b.put(it.code[e][k] >> 1, 7);
    for (int e = 0; e < 2; ++e) b.put(it.code[e][0] & 1, 1);
    for (int i = 0; i < 16; ++i) b.put(it.index[i], i ? 4 : 3);
    _mm_storeu_si128(reinterpret_cast<__m128i*>(out), _mm_set_epi64x(int64_t(b.word[1]), int64_t(b.word[0])));
}

void writeSplitAlpha(const Part& colour, const Part& alpha, int lane, uint8_t* out) {
    Lane it(colour, lane, 3), a(alpha, lane, 4);
    it.settle(0, 4);
    a.settle(0, 4);
    Bits b;
    b.put(32, 6);
    b.put(0, 2);
    for (int k = 0; k < 3; ++k) for (int e = 0; e < 2; ++e) b.put(it.code[e][k], 7);
    for (int e = 0; e < 2; ++e) b.put(a.code[e][3], 8);
    for (int i = 0; i < 16; ++i) b.put(it.index[i], i ? 2 : 1);
    for (int i = 0; i < 16; ++i) b.put(a.index[i], i ? 2 : 1);
    _mm_storeu_si128(reinterpret_cast<__m128i*>(out), _mm_set_epi64x(int64_t(b.word[1]), int64_t(b.word[0])));
}

void writeTwo(int mode, const Format& f, const Part parts[2], int partition, int lane, uint8_t* out) {
    Lane it[2] = {Lane(parts[0], lane, f.channels), Lane(parts[1], lane, f.channels)};
    const unsigned second = partitions[partition];
    const int anchor = anchors[partition], width = f.steps == 8 ? 3 : 2;
    it[0].settle(0, f.steps);
    it[1].settle(anchor, f.steps);
    Bits b;
    b.put(1u << mode, mode + 1);
    b.put(partition, 6);
    for (int k = 0; k < f.channels; ++k) for (auto& part : it) for (int e = 0; e < 2; ++e) b.put(part.code[e][k] >> 1, f.bits - 1);
    for (auto& part : it) for (int e = 0; e < (f.parity == Parity::shared ? 1 : 2); ++e) b.put(part.code[e][0] & 1, 1);
    for (int i = 0; i < 16; ++i) b.put(it[second >> i & 1].index[i], width - (i == 0 || i == anchor));
    _mm_storeu_si128(reinterpret_cast<__m128i*>(out), _mm_set_epi64x(int64_t(b.word[1]), int64_t(b.word[0])));
}

/// Ends of seven bits whose first step between them is a given value.
struct Flat {
    uint8_t low[256], high[256];
    Flat() {
        int off[256];
        for (auto& value : off) value = 999;
        for (int a = 0; a < 128; ++a) for (int b = 0; b < 128; ++b) {
            const int x = a << 1 | a >> 6, y = b << 1 | b >> 6, shown = (43 * x + 21 * y + 32) >> 6;
            for (int v = shown ? shown - 1 : 0; v <= shown + 1 && v < 256; ++v) {
                const int error = v > shown ? v - shown : shown - v;
                if (error < off[v]) { off[v] = error; low[v] = uint8_t(a); high[v] = uint8_t(b); }
            }
        }
    }
};

void writeFlat(const uint8_t* texel, const Flat& flat, uint8_t* out) {
    Bits b;
    b.put(32, 6);
    b.put(0, 2);
    for (int k = 0; k < 3; ++k) { b.put(flat.low[texel[k]], 7); b.put(flat.high[texel[k]], 7); }
    b.put(texel[3], 8);
    b.put(texel[3], 8);
    for (int i = 0; i < 16; ++i) b.put(1, i ? 2 : 1);
    b.put(0, 31);
    _mm_storeu_si128(reinterpret_cast<__m128i*>(out), _mm_set_epi64x(int64_t(b.word[1]), int64_t(b.word[0])));
}

struct Job {
    const uint8_t* picture;
    ptrdiff_t stride;
    int columns, rows, level;
    bool straight;
    uint8_t* blocks;
    volatile long next = 0, done = 0;
};

struct alignas(32) Row {
    // Texels of the blocks of a row that are not of one colour, with their column.
    uint8_t (*texels)[64];
    int* column;
};

void load(const uint8_t (*texels)[64], const int* which, int count, Texels& t) {
    alignas(32) float value[8];
    alignas(32) int32_t opaque[8];
    for (int lane = 0; lane < 8; ++lane) {
        opaque[lane] = -1;
        const uint8_t* own = texels[which[lane < count ? lane : 0]];
        for (int i = 0; i < 16; ++i) if (own[i * 4 + 3] != 255) opaque[lane] = 0;
    }
    t.opaque = _mm256_castsi256_ps(_mm256_load_si256(reinterpret_cast<const __m256i*>(opaque)));
    for (int i = 0; i < 16; ++i) for (int k = 0; k < 4; ++k) {
        for (int lane = 0; lane < 8; ++lane) value[lane] = texels[which[lane < count ? lane : 0]][i * 4 + k];
        t.at[i][k] = _mm256_load_ps(value);
    }
}

/// Colours nobody sees take the mean of the visible ones beside them, which costs the block nothing.
void hide(uint8_t* texels) {
    int sum[3] = {}, count = 0;
    for (int i = 0; i < 16; ++i) if (texels[i * 4 + 3]) { ++count; for (int k = 0; k < 3; ++k) sum[k] += texels[i * 4 + k]; }
    if (count == 0 || count == 16) return;
    for (int i = 0; i < 16; ++i) if (!texels[i * 4 + 3]) for (int k = 0; k < 3; ++k) texels[i * 4 + k] = uint8_t(sum[k] / count);
}

void encodeRow(const Job& job, int y, Row& row, const Flat& flat) {
    uint8_t* out = job.blocks + size_t(y) * job.columns * 16;
    int busy = 0;
    for (int x = 0; x < job.columns; ++x) {
        uint8_t* texels = row.texels[busy];
        __m128i line[4];
        for (int r = 0; r < 4; ++r) {
            line[r] = _mm_loadu_si128(reinterpret_cast<const __m128i*>(job.picture + (ptrdiff_t(y) * 4 + r) * job.stride + size_t(x) * 16));
            _mm_storeu_si128(reinterpret_cast<__m128i*>(texels + r * 16), line[r]);
        }
        const __m128i first = _mm_shuffle_epi32(line[0], 0);
        const __m128i same = _mm_and_si128(_mm_and_si128(_mm_cmpeq_epi32(line[0], first), _mm_cmpeq_epi32(line[1], first)),
            _mm_and_si128(_mm_cmpeq_epi32(line[2], first), _mm_cmpeq_epi32(line[3], first)));
        if (_mm_movemask_epi8(same) == 0xffff) { writeFlat(texels, flat, out + size_t(x) * 16); continue; }
        if (job.straight) hide(texels);
        row.column[busy++] = x;
    }
    F everywhere[16];
    for (auto& mask : everywhere) mask = _mm256_castsi256_ps(_mm256_set1_epi32(-1));
    int* left = row.column + job.columns;
    alignas(32) float error[8];
    int waiting = 0;
    float* kept = reinterpret_cast<float*>(left + job.columns);
    for (int at = 0; at < busy; at += 8) {
        int which[8];
        const int count = busy - at < 8 ? busy - at : 8;
        for (int lane = 0; lane < 8; ++lane) which[lane] = at + (lane < count ? lane : 0);
        Texels t;
        load(row.texels, which, count, t);
        Part one, colour, alpha;
        encode(t, everywhere, mode6, job.level ? 2 : 1, one);
        F total = one.error;
        F split = none();
        if (_mm256_movemask_ps(t.opaque) != 0xff) {
            encode(t, everywhere, mode5, 1, colour);
            encodeAlpha(t, alpha);
            split = _mm256_andnot_ps(t.opaque, (colour.error + alpha.error) < one.error);
            total = pick(total, colour.error + alpha.error, split);
        }
        const int splits = _mm256_movemask_ps(split);
        _mm256_store_ps(error, total);
        for (int lane = 0; lane < count; ++lane) {
            uint8_t* block = out + size_t(row.column[at + lane]) * 16;
            if (splits >> lane & 1) writeSplitAlpha(colour, alpha, lane, block); else writeOne(one, lane, block);
            // One level per channel is as exact as the eye and the source are.
            if (job.level && error[lane] > 64.f) { left[waiting] = at + lane; kept[waiting++] = error[lane]; }
        }
    }
    const int wanted = job.level > 1 ? 3 : 1;
    // Opaque blocks and others use different modes: keep them apart so that no lane is wasted.
    for (int kind = 0; kind < 2 && waiting; ++kind) {
        int queue[8], place[8], count = 0;
        for (int n = 0; n <= waiting; ++n) {
            if (n < waiting) {
                bool opaque = true;
                for (int i = 0; i < 16 && opaque; ++i) opaque = row.texels[left[n]][i * 4 + 3] == 255;
                if (opaque != (kind == 0)) continue;
                queue[count] = left[n];
                place[count++] = n;
                if (count < 8) continue;
            }
            if (!count) continue;
            for (int lane = count; lane < 8; ++lane) queue[lane] = queue[0];
            Texels t;
            load(row.texels, queue, 8, t);
            F found[3];
            estimate(t, found, wanted);
            for (int lane = 0; lane < 8; ++lane) error[lane] = kept[place[lane < count ? lane : 0]];
            F best = _mm256_load_ps(error);
            for (int n2 = 0; n2 < wanted; ++n2) {
                const I number = _mm256_cvtps_epi32(found[n2]);
                alignas(32) int32_t name[8], mask[8];
                _mm256_store_si256(reinterpret_cast<__m256i*>(name), number);
                for (int lane = 0; lane < 8; ++lane) mask[lane] = partitions[name[lane]];
                const I bits = _mm256_load_si256(reinterpret_cast<const __m256i*>(mask));
                F member[2][16];
                for (int i = 0; i < 16; ++i) {
                    member[1][i] = _mm256_castsi256_ps(_mm256_srai_epi32(_mm256_sllv_epi32(bits, _mm256_set1_epi32(31 - i)), 31));
                    member[0][i] = outside(member[1][i]);
                }
                for (int m = 0; m < (kind ? 1 : 2); ++m) {
                    const Format& f = kind ? mode7 : m ? mode3 : mode1;
                    Part parts[2];
                    for (int s = 0; s < 2; ++s) encode(t, member[s], f, 1, parts[s]);
                    const F sum = parts[0].error + parts[1].error, better = sum < best;
                    best = least(sum, best);
                    const int lanes = _mm256_movemask_ps(better);
                    for (int lane = 0; lane < count; ++lane) if (lanes >> lane & 1)
                        writeTwo(kind ? 7 : m ? 3 : 1, f, parts, name[lane], lane, out + size_t(row.column[queue[lane]]) * 16);
                }
            }
            count = 0;
        }
    }
}

void work(Job& job) {
    static const Flat flat;
    Row row{};
    void* memory = HeapAlloc(GetProcessHeap(), 0, size_t(job.columns + 1) * (64 + 3 * 4) + 64);
    if (!memory) return;
    row.texels = static_cast<uint8_t (*)[64]>(memory);
    row.column = reinterpret_cast<int*>(static_cast<uint8_t*>(memory) + size_t(job.columns + 1) * 64);
    for (long y; (y = _InterlockedIncrement(&job.next) - 1) < job.rows; _InterlockedIncrement(&job.done)) encodeRow(job, y, row, flat);
    HeapFree(GetProcessHeap(), 0, memory);
}

void CALLBACK help(PTP_CALLBACK_INSTANCE, void* job, PTP_WORK) { work(*static_cast<Job*>(job)); }
} // namespace

/// Whether this processor can run the encoder.
extern "C" __declspec(dllexport) int bc7_supported() noexcept {
    int info[4];
    __cpuid(info, 0);
    if (info[0] < 7) return 0;
    __cpuid(info, 1);
    const bool fma = info[2] >> 12 & 1, saved = info[2] >> 27 & 1, avx = info[2] >> 28 & 1, popcnt = info[2] >> 23 & 1;
    if (!fma || !saved || !avx || !popcnt || (_xgetbv(0) & 6) != 6) return 0;
    __cpuidex(info, 7, 0);
    return (info[1] >> 5 & 1) && (info[1] >> 3 & 1);  // AVX2, BMI1
}

/// Encodes a picture whose sides are multiples of four. `picture` is its first stored row; `stride` is
/// negative for one kept top down. Level 0 is quick, 1 normal, 2 thorough. `straight` pictures hide
/// colours under full transparency.
extern "C" __declspec(dllexport) int bc7_encode(const uint8_t* picture, ptrdiff_t stride, int width, int height,
    uint8_t* blocks, int level, int straight, int threads) noexcept {
    if (!picture || !blocks || width < 4 || height < 4 || width % 4 || height % 4 || width > 16384 || height > 16384) return 0;
    Job job{picture, stride, width / 4, height / 4, level, straight != 0, blocks};
    if (threads > job.rows) threads = job.rows;
    const PTP_WORK helpers = threads > 1 ? CreateThreadpoolWork(help, &job, nullptr) : nullptr;
    for (int i = 1; helpers && i < threads && i <= 32; ++i) SubmitThreadpoolWork(helpers);
    work(job);
    if (helpers) {
        // On a busy computer a helper may not have begun when everything is done. It is called off then.
        WaitForThreadpoolWorkCallbacks(helpers, TRUE);
        CloseThreadpoolWork(helpers);
    }
    return job.done == job.rows;
}

/// Halves a picture, by the mean of four texels. Straight colours count by their coverage.
extern "C" __declspec(dllexport) void halve_picture(const uint8_t* in, int width, int height, uint8_t* out, int straight) noexcept {
    const int w = width / 2, h = height / 2;
    for (int y = 0; y < h; ++y) for (int x = 0; x < w; ++x, out += 4) {
        const uint8_t* q[4];
        for (int i = 0; i < 4; ++i) q[i] = in + 4 * (size_t(2 * y + (i >> 1)) * width + 2 * x + (i & 1));
        const int cover = q[0][3] + q[1][3] + q[2][3] + q[3][3];
        for (int k = 0; k < 3; ++k) {
            if (straight && cover) out[k] = uint8_t((q[0][k] * q[0][3] + q[1][k] * q[1][3] + q[2][k] * q[2][3] + q[3][k] * q[3][3] + cover / 2) / cover);
            else out[k] = uint8_t((q[0][k] + q[1][k] + q[2][k] + q[3][k] + 2) >> 2);
        }
        out[3] = uint8_t((cover + 2) >> 2);
    }
}

/// Squared error of what is visible, summed over all channels. Straight colours count by their coverage.
extern "C" __declspec(dllexport) uint64_t picture_error(const uint8_t* a, const uint8_t* b, size_t pixels, int straight) noexcept {
    uint64_t sum = 0;
    for (size_t i = 0; i < pixels; ++i, a += 4, b += 4) {
        const int alpha = a[3] - b[3];
        sum += uint64_t(alpha * alpha);
        for (int k = 0; k < 3; ++k) {
            const int off = straight ? (a[k] * a[3] - b[k] * b[3]) / 255 : a[k] - b[k];
            sum += uint64_t(off * off);
        }
    }
    return sum;
}
