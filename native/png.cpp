// PNG writer for decoded textures, and the checksum of Ogg pages. Both feed the offline worker only.
//
// A picture is cut into strips that are filtered and compressed on their own, on several threads.
// The strips are DEFLATE blocks ending on a byte boundary (an empty stored block, as zlib's sync
// flush writes), so together they are one valid stream and any reader can open the file.
#include <algorithm>
#include <array>
#include <atomic>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <emmintrin.h>
#include <intrin.h>
#include <new>
#include <thread>
#include <vector>

namespace {
using Bytes = std::vector<uint8_t>;

template <uint32_t Polynomial, bool Reflected> constexpr auto crc_tables() {
    std::array<std::array<uint32_t, 256>, 8> tables{};
    for (uint32_t i = 0; i < 256; ++i) {
        uint32_t value = Reflected ? i : i << 24;
        for (int bit = 0; bit < 8; ++bit) {
            if constexpr (Reflected) value = value & 1 ? value >> 1 ^ Polynomial : value >> 1;
            else value = value & 0x80000000u ? value << 1 ^ Polynomial : value << 1;
        }
        tables[0][i] = value;
    }
    for (int t = 1; t < 8; ++t)
        for (uint32_t i = 0; i < 256; ++i) {
            const uint32_t last = tables[t - 1][i];
            tables[t][i] = Reflected ? last >> 8 ^ tables[0][last & 255] : last << 8 ^ tables[0][last >> 24];
        }
    return tables;
}
constexpr auto png_table = crc_tables<0xedb88320u, true>();
constexpr auto ogg_table = crc_tables<0x04c11db7u, false>();

uint32_t read32(const uint8_t* p) { uint32_t v; std::memcpy(&v, p, 4); return v; }

uint32_t png_crc(uint32_t crc, const uint8_t* p, size_t size) {
    crc = ~crc;
    for (; size >= 8; p += 8, size -= 8) {
        const uint32_t a = read32(p) ^ crc, b = read32(p + 4);
        crc = png_table[7][a & 255] ^ png_table[6][a >> 8 & 255] ^ png_table[5][a >> 16 & 255] ^ png_table[4][a >> 24]
            ^ png_table[3][b & 255] ^ png_table[2][b >> 8 & 255] ^ png_table[1][b >> 16 & 255] ^ png_table[0][b >> 24];
    }
    while (size--) crc = crc >> 8 ^ png_table[0][(crc ^ *p++) & 255];
    return ~crc;
}

constexpr uint32_t adler_base = 65521;
uint32_t adler32(const uint8_t* p, size_t size) {
    uint32_t a = 1, b = 0;
    while (size) {
        size_t run = std::min<size_t>(size, 5552);
        size -= run;
        while (run--) { a += *p++; b += a; }
        a %= adler_base; b %= adler_base;
    }
    return b << 16 | a;
}
uint32_t adler_join(uint32_t first, uint32_t second, size_t length) {
    const uint32_t rest = uint32_t(length % adler_base);
    const uint32_t a1 = first & 0xffff, b1 = first >> 16, a2 = second & 0xffff, b2 = second >> 16;
    const uint32_t a = (a1 + a2 + adler_base - 1) % adler_base;
    const uint32_t b = uint32_t((uint64_t(rest) * (a1 + adler_base - 1) + b1 + b2) % adler_base);
    return b << 16 | a;
}

// ---- DEFLATE

constexpr int min_match = 4, max_match = 258, window = 32768;
constexpr uint8_t length_extra[29] = {0,0,0,0,0,0,0,0,1,1,1,1,2,2,2,2,3,3,3,3,4,4,4,4,5,5,5,5,0};
constexpr uint16_t length_base[29] = {3,4,5,6,7,8,9,10,11,13,15,17,19,23,27,31,35,43,51,59,67,83,99,115,131,163,195,227,258};
constexpr uint8_t distance_extra[30] = {0,0,0,0,1,1,2,2,3,3,4,4,5,5,6,6,7,7,8,8,9,9,10,10,11,11,12,12,13,13};
constexpr uint16_t distance_base[30] = {1,2,3,4,5,7,9,13,17,25,33,49,65,97,129,193,257,385,513,769,1025,1537,2049,3073,4097,6145,8193,12289,16385,24577};
constexpr auto length_code = [] {
    std::array<uint8_t, 259> codes{};
    for (int code = 0; code < 29; ++code)
        for (int l = length_base[code]; l < (code == 28 ? 259 : code == 27 ? 258 : length_base[code + 1]); ++l) codes[l] = uint8_t(code);
    return codes;
}();
int distance_code(uint32_t distance) {
    if (distance <= 4) return int(distance) - 1;
    unsigned long top;
    _BitScanReverse(&top, distance - 1);
    return int(2 * top + ((distance - 1) >> (top - 1) & 1));
}

struct BitWriter {
    Bytes& out;
    uint64_t bits = 0;
    int count = 0;
    void put(uint32_t value, int length) {
        bits |= uint64_t(value) << count;
        count += length;
        if (count >= 32) {
            const size_t at = out.size();
            out.resize(at + 4);
            const uint32_t word = uint32_t(bits);
            std::memcpy(out.data() + at, &word, 4);
            bits >>= 32; count -= 32;
        }
    }
    void align() {
        while (count > 0) { out.push_back(uint8_t(bits)); bits >>= 8; count -= 8; }
        bits = 0; count = 0;
    }
};

struct Codes { uint8_t length[288]{}; uint16_t code[288]{}; };

// Code lengths of a Huffman tree, then shortened to the limit as miniz does: overlong codes are
// cut and the space they take too much is won back from the longest of the shorter ones.
void build_codes(const uint32_t* counts, int size, int limit, Codes& codes) {
    struct Node { uint32_t weight; int left, right; };
    std::vector<std::pair<uint32_t, int>> used;
    for (int i = 0; i < size; ++i) { codes.length[i] = 0; if (counts[i]) used.push_back({counts[i], i}); }
    if (used.size() < 2) {
        // A reader wants a complete code even for one symbol.
        const int only = used.empty() ? 0 : used[0].second;
        codes.length[only] = 1; codes.length[only ? 0 : 1] = 1;
    } else {
        std::sort(used.begin(), used.end());
        const int leaves = int(used.size());
        std::vector<Node> nodes;
        nodes.reserve(leaves * 2);
        for (auto& [weight, symbol] : used) nodes.push_back({weight, -1, symbol});
        int leaf = 0, inner = leaves;
        auto smallest = [&] {
            if (leaf < leaves && (inner >= int(nodes.size()) || nodes[leaf].weight <= nodes[inner].weight)) return leaf++;
            return inner++;
        };
        while (int(nodes.size()) < 2 * leaves - 1) {
            const int a = smallest(), b = smallest();
            nodes.push_back({nodes[a].weight + nodes[b].weight, a, b});
        }
        std::vector<int> depth(nodes.size());
        std::array<int, 64> per_length{};
        for (int i = int(nodes.size()) - 1; i >= 0; --i) {
            if (nodes[i].left < 0) { ++per_length[std::min(depth[i], limit)]; continue; }
            depth[nodes[i].left] = depth[nodes[i].right] = std::min(depth[i] + 1, 63);
        }
        uint32_t total = 0;
        for (int l = 1; l <= limit; ++l) total += uint32_t(per_length[l]) << (limit - l);
        while (total != 1u << limit) {
            --per_length[limit];
            for (int l = limit - 1; l > 0; --l)
                if (per_length[l]) { --per_length[l]; per_length[l + 1] += 2; break; }
            --total;
        }
        int next = leaves - 1; // the most frequent get the shortest codes
        for (int l = 1; l <= limit; ++l)
            for (int n = per_length[l]; n--; --next) codes.length[used[next].second] = uint8_t(l);
    }
    std::array<uint16_t, 17> per_length{}, start{};
    for (int i = 0; i < size; ++i) ++per_length[codes.length[i]];
    per_length[0] = 0;
    for (int l = 1, code = 0; l <= limit; ++l) start[l] = uint16_t(code = (code + per_length[l - 1]) << 1);
    for (int i = 0; i < size; ++i) {
        const int length = codes.length[i];
        if (!length) continue;
        uint32_t code = start[length]++, reversed = 0;
        for (int bit = 0; bit < length; ++bit, code >>= 1) reversed = reversed << 1 | (code & 1);
        codes.code[i] = uint16_t(reversed);
    }
}

struct Block {
    // A literal is below 256, a match is 1 << 31 | length << 16 | distance.
    std::vector<uint32_t> tokens;
    uint32_t literals[288]{}, distances[32]{};
    void clear() { tokens.clear(); std::memset(literals, 0, sizeof literals); std::memset(distances, 0, sizeof distances); }
};

void write_block(BitWriter& bits, Block& block) {
    ++block.literals[256];
    Codes literal, distance, meta;
    build_codes(block.literals, 286, 15, literal);
    build_codes(block.distances, 30, 15, distance);
    int literals = 286, distances = 30;
    while (literals > 257 && !literal.length[literals - 1]) --literals;
    while (distances > 1 && !distance.length[distances - 1]) --distances;
    uint8_t lengths[316];
    std::memcpy(lengths, literal.length, literals);
    std::memcpy(lengths + literals, distance.length, distances);
    const int total = literals + distances;
    struct Run { uint8_t symbol, extra; };
    std::vector<Run> runs;
    uint32_t counts[19]{};
    auto add = [&](int symbol, int extra) { runs.push_back({uint8_t(symbol), uint8_t(extra)}); ++counts[symbol]; };
    for (int i = 0; i < total;) {
        int run = 1;
        while (i + run < total && lengths[i + run] == lengths[i]) ++run;
        const int value = lengths[i];
        i += run;
        if (value == 0) {
            for (; run >= 11; run -= std::min(run, 138)) add(18, std::min(run, 138) - 11);
            if (run >= 3) { add(17, run - 3); run = 0; }
        } else {
            add(value, 0); --run;
            while (run >= 3) { const int part = std::min(run, 6); add(16, part - 3); run -= part; }
        }
        while (run-- > 0) add(value, 0);
    }
    build_codes(counts, 19, 7, meta);
    constexpr uint8_t order[19] = {16,17,18,0,8,7,9,6,10,5,11,4,12,3,13,2,14,1,15};
    int metas = 19;
    while (metas > 4 && !meta.length[order[metas - 1]]) --metas;
    bits.put(0b100, 3); // not the last block, dynamic codes
    bits.put(literals - 257, 5); bits.put(distances - 1, 5); bits.put(metas - 4, 4);
    for (int i = 0; i < metas; ++i) bits.put(meta.length[order[i]], 3);
    for (auto [symbol, extra] : runs) {
        bits.put(meta.code[symbol], meta.length[symbol]);
        if (symbol >= 16) bits.put(extra, symbol == 16 ? 2 : symbol == 17 ? 3 : 7);
    }
    for (uint32_t token : block.tokens) {
        if (token < 256) { bits.put(literal.code[token], literal.length[token]); continue; }
        const uint32_t length = token >> 16 & 0x7fff, far = token & 0xffff;
        const int l = length_code[length], d = distance_code(far + 1);
        bits.put(literal.code[257 + l], literal.length[257 + l]);
        if (length_extra[l]) bits.put(length - length_base[l], length_extra[l]);
        bits.put(distance.code[d], distance.length[d]);
        if (distance_extra[d]) bits.put(far + 1 - distance_base[d], distance_extra[d]);
    }
    bits.put(literal.code[256], literal.length[256]);
}

int match_length(const uint8_t* a, const uint8_t* b, int limit) {
    int length = 0;
    while (length + 8 <= limit) {
        uint64_t x, y;
        std::memcpy(&x, a + length, 8); std::memcpy(&y, b + length, 8);
        if (x != y) { unsigned long bit; _BitScanForward64(&bit, x ^ y); return length + int(bit >> 3); }
        length += 8;
    }
    while (length < limit && a[length] == b[length]) ++length;
    return length;
}

// Greedy matches from the two latest places with the same four bytes.
void compress(const uint8_t* data, size_t size, Bytes& out) {
    constexpr int hash_bits = 15;
    static thread_local std::vector<uint32_t> table;
    table.assign(size_t(2) << hash_bits, UINT32_MAX);
    out.reserve(size / 2);
    BitWriter bits{out};
    Block block;
    block.tokens.reserve(1 << 16);
    size_t at = 0, misses = 0;
    auto slot = [&](size_t position) { return size_t(read32(data + position) * 2654435761u >> (32 - hash_bits)) * 2; };
    auto literal = [&](uint8_t value) { block.tokens.push_back(value); ++block.literals[value]; };
    while (at < size) {
        if (block.tokens.size() >= 65000) { write_block(bits, block); block.clear(); }
        const int limit = int(std::min<size_t>(max_match, size - at));
        int best = 0; uint32_t distance = 0;
        if (limit >= min_match + 4) {
            uint32_t* places = &table[slot(at)];
            for (int i = 0; i < 2; ++i) {
                const uint32_t place = places[i];
                if (place == UINT32_MAX || at - place > window) continue;
                if (read32(data + place) != read32(data + at)) continue;
                const int length = match_length(data + place, data + at, limit);
                if (length > best) { best = length; distance = uint32_t(at - place); }
            }
            places[1] = places[0]; places[0] = uint32_t(at);
        }
        if (best < min_match) {
            literal(data[at++]);
            // Noise has no matches: look less often the longer there was none.
            for (size_t skip = std::min<size_t>(++misses >> 6, 12); skip && at < size; --skip) literal(data[at++]);
            continue;
        }
        misses = 0;
        block.tokens.push_back(0x80000000u | uint32_t(best) << 16 | (distance - 1));
        ++block.literals[257 + length_code[best]];
        ++block.distances[distance_code(distance)];
        const size_t end = at + best;
        for (size_t p = at + 1; p < end && p + 4 <= size; p += best > 32 ? 8 : 2) {
            uint32_t* places = &table[slot(p)];
            places[1] = places[0]; places[0] = uint32_t(p);
        }
        at = end;
    }
    if (!block.tokens.empty()) write_block(bits, block);
    bits.put(0, 3); // an empty stored block brings the strip to a byte boundary
    bits.align();
    const uint8_t empty[] = {0, 0, 0xff, 0xff};
    out.insert(out.end(), empty, empty + 4);
}

// ---- PNG

// The filter with the least sum of absolute differences, the usual measure for a row.
uint64_t cost(const uint8_t* row, size_t size) {
    __m128i sum = _mm_setzero_si128();
    const __m128i zero = sum;
    size_t i = 0;
    for (; i + 16 <= size; i += 16) {
        const __m128i v = _mm_loadu_si128(reinterpret_cast<const __m128i*>(row + i));
        sum = _mm_add_epi64(sum, _mm_sad_epu8(_mm_min_epu8(v, _mm_sub_epi8(zero, v)), zero));
    }
    uint64_t total = uint64_t(_mm_cvtsi128_si64(sum)) + uint64_t(_mm_cvtsi128_si64(_mm_srli_si128(sum, 8)));
    for (; i < size; ++i) total += std::min<int>(row[i], 256 - row[i]);
    return total;
}

void filter_paeth(const uint8_t* row, const uint8_t* above, size_t size, int bpp, uint8_t* out) {
    size_t i = 0;
    for (; i < size_t(bpp); ++i) out[i] = uint8_t(row[i] - above[i]);
    const __m128i zero = _mm_setzero_si128();
    auto predict = [&](__m128i a, __m128i b, __m128i c) {
        const __m128i pa = _mm_sub_epi16(b, c), pb = _mm_sub_epi16(a, c), pc = _mm_add_epi16(pa, pb);
        auto magnitude = [&](__m128i v) { return _mm_max_epi16(v, _mm_sub_epi16(zero, v)); };
        const __m128i da = magnitude(pa), db = magnitude(pb), dc = magnitude(pc);
        const __m128i least = _mm_min_epi16(dc, _mm_min_epi16(da, db));
        auto pick = [](__m128i mask, __m128i x, __m128i y) { return _mm_or_si128(_mm_and_si128(mask, x), _mm_andnot_si128(mask, y)); };
        return pick(_mm_cmpeq_epi16(least, da), a, pick(_mm_cmpeq_epi16(least, db), b, c));
    };
    for (; i + 16 <= size; i += 16) {
        auto load = [](const uint8_t* p) { return _mm_loadu_si128(reinterpret_cast<const __m128i*>(p)); };
        const __m128i a = load(row + i - bpp), b = load(above + i), c = load(above + i - bpp);
        const __m128i low = predict(_mm_unpacklo_epi8(a, zero), _mm_unpacklo_epi8(b, zero), _mm_unpacklo_epi8(c, zero));
        const __m128i high = predict(_mm_unpackhi_epi8(a, zero), _mm_unpackhi_epi8(b, zero), _mm_unpackhi_epi8(c, zero));
        _mm_storeu_si128(reinterpret_cast<__m128i*>(out + i), _mm_sub_epi8(load(row + i), _mm_packus_epi16(low, high)));
    }
    for (; i < size; ++i) {
        const int a = row[i - bpp], b = above[i], c = above[i - bpp];
        const int pa = std::abs(b - c), pb = std::abs(a - c), pc = std::abs(a + b - 2 * c);
        out[i] = uint8_t(row[i] - (pa <= pb && pa <= pc ? a : pb <= pc ? b : c));
    }
}

void filter_row(const uint8_t* row, const uint8_t* above, size_t size, int bpp, uint8_t* out, uint8_t* trial) {
    const uint8_t* best = row;
    uint64_t least = cost(row, size);
    int type = 0, spare = 0;
    uint8_t* room[2] = {trial, trial + size};
    auto consider = [&](int filter) {
        const uint64_t value = cost(room[spare], size);
        if (value < least) { least = value; best = room[spare]; type = filter; spare ^= 1; }
    };
    if (least && above) {
        uint8_t* to = room[spare];
        for (size_t i = 0; i < size; ++i) to[i] = uint8_t(row[i] - above[i]);
        consider(2);
    }
    if (least) {
        uint8_t* to = room[spare];
        std::memcpy(to, row, bpp);
        for (size_t i = bpp; i < size; ++i) to[i] = uint8_t(row[i] - row[i - bpp]);
        consider(1);
    }
    if (least && above) { filter_paeth(row, above, size, bpp, room[spare]); consider(4); }
    out[0] = uint8_t(type);
    std::memcpy(out + 1, best, size);
}

void put32(Bytes& out, uint32_t value) { for (int shift = 24; shift >= 0; shift -= 8) out.push_back(uint8_t(value >> shift)); }
void chunk(Bytes& out, const char* kind, const uint8_t* data, size_t size) {
    put32(out, uint32_t(size));
    const size_t start = out.size();
    out.insert(out.end(), kind, kind + 4);
    out.insert(out.end(), data, data + size);
    put32(out, png_crc(0, out.data() + start, size + 4));
}

struct Strip { Bytes file; uint32_t adler = 1; size_t size = 0; };
}

// RGBA rows without padding. An opaque picture is stored as RGB. The result belongs to the caller,
// who gives it back with free_picture; null when there is no memory for it.
extern "C" __declspec(dllexport) uint8_t* encode_png(
    const uint8_t* rgba, int width, int height, int threads, size_t* size) noexcept try {
    if (!rgba || !size || width <= 0 || height <= 0 || width > 32768 || height > 32768) return nullptr;
    const size_t pixels = size_t(width) * height;
    bool opaque = true;
    {
        const __m128i mask = _mm_set1_epi32(int(0xff000000));
        size_t i = 0;
        for (; opaque && i + 4 <= pixels; i += 4)
            opaque = _mm_movemask_epi8(_mm_cmpeq_epi8(_mm_or_si128(_mm_loadu_si128(reinterpret_cast<const __m128i*>(rgba + i * 4)), _mm_andnot_si128(mask, _mm_set1_epi8(-1))), _mm_set1_epi8(-1))) == 0xffff;
        for (; opaque && i < pixels; ++i) opaque = rgba[i * 4 + 3] == 255;
    }
    const int bpp = opaque ? 3 : 4;
    const size_t stride = size_t(width) * bpp;
    const int rows = std::max(1, int((size_t(2) << 20) / (stride + 1)));
    const int count = (height + rows - 1) / rows;
    std::vector<Strip> strips(count);
    std::atomic<int> next{0};
    std::atomic<bool> failed{false};
    auto work = [&]() noexcept {
        try {
            Bytes raw, trial(stride * 2), lines(opaque ? stride * 2 : 0), packed;
            for (int index; !failed && (index = next++) < count;) {
                const int top = index * rows, bottom = std::min(height, top + rows);
                raw.resize((stride + 1) * (bottom - top));
                auto line = [&](int y, uint8_t* room) -> const uint8_t* {
                    const uint8_t* source = rgba + size_t(y) * width * 4;
                    if (!opaque) return source;
                    for (int x = 0; x < width; ++x, source += 4, room += 3) { room[0] = source[0]; room[1] = source[1]; room[2] = source[2]; }
                    return room - stride;
                };
                uint8_t* room = lines.data();
                const uint8_t* above = top ? line(top - 1, room) : nullptr;
                for (int y = top; y < bottom; ++y) {
                    const uint8_t* row = line(y, opaque ? room + (y - top + 1 & 1) * stride : nullptr);
                    filter_row(row, above, stride, bpp, raw.data() + (stride + 1) * (y - top), trial.data());
                    above = row;
                }
                packed.clear();
                if (!index) { packed.push_back(0x78); packed.push_back(0x01); }
                compress(raw.data(), raw.size(), packed);
                Strip& strip = strips[index];
                strip.adler = adler32(raw.data(), raw.size());
                strip.size = raw.size();
                strip.file.reserve(packed.size() + 12);
                chunk(strip.file, "IDAT", packed.data(), packed.size());
            }
        } catch (...) { failed = true; }
    };
    {
        std::vector<std::jthread> pool;
        for (int i = 1; i < std::min(std::clamp(threads, 1, 16), count); ++i) pool.emplace_back(work);
        work();
    }
    if (failed) return nullptr;
    Bytes head{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}, info, tail;
    put32(info, width); put32(info, height);
    for (int value : {8, opaque ? 2 : 6, 0, 0, 0}) info.push_back(uint8_t(value));
    chunk(head, "IHDR", info.data(), info.size());
    uint32_t adler = 1;
    size_t total = head.size();
    for (const auto& strip : strips) { adler = adler_join(adler, strip.adler, strip.size); total += strip.file.size(); }
    Bytes last{0x03, 0x00}; // the final block, empty, with fixed codes
    put32(last, adler);
    chunk(tail, "IDAT", last.data(), last.size());
    chunk(tail, "IEND", nullptr, 0);
    total += tail.size();
    auto* result = static_cast<uint8_t*>(std::malloc(total));
    if (!result) return nullptr;
    uint8_t* to = result;
    auto append = [&](const Bytes& part) { std::memcpy(to, part.data(), part.size()); to += part.size(); };
    append(head);
    for (const auto& strip : strips) append(strip.file);
    append(tail);
    *size = total;
    return result;
} catch (...) { return nullptr; }

extern "C" __declspec(dllexport) void free_picture(uint8_t* picture) noexcept { std::free(picture); }

extern "C" __declspec(dllexport) uint32_t ogg_page_crc(const uint8_t* p, size_t size) noexcept {
    uint32_t crc = 0;
    for (; p && size >= 8; p += 8, size -= 8) {
        crc ^= _byteswap_ulong(read32(p));
        crc = ogg_table[7][crc >> 24] ^ ogg_table[6][crc >> 16 & 255] ^ ogg_table[5][crc >> 8 & 255] ^ ogg_table[4][crc & 255]
            ^ ogg_table[3][p[4]] ^ ogg_table[2][p[5]] ^ ogg_table[1][p[6]] ^ ogg_table[0][p[7]];
    }
    while (p && size--) crc = crc << 8 ^ ogg_table[0][crc >> 24 ^ *p++];
    return crc;
}
