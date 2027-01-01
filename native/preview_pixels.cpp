// Pixel statistics of a page, the same as the Pillow fallback in python/quality.py.
#include <algorithm>
#include <cstddef>
#include <cstdint>

// Accumulate per-strip counts. Both decisions use totals for the entire page.
extern "C" __declspec(dllexport) void count_page_alpha(
    const uint8_t* rgba, size_t pixels, uint64_t* counts) noexcept {
    if (!rgba || !counts) return;
    uint64_t transparent = 0, coloured = 0, samples = 0, over = 0;
    for (size_t i = 0; i < pixels; ++i, rgba += 4) {
        const int alpha = rgba[3];
        if (alpha == 0) {
            ++transparent;
            coloured += std::max({rgba[0], rgba[1], rgba[2]}) > 8;
        } else if (alpha >= 17 && alpha <= 239) {
            ++samples;
            over += std::max({rgba[0], rgba[1], rgba[2]}) > alpha + 16;
        }
    }
    counts[0] += transparent;
    counts[1] += coloured;
    counts[2] += samples;
    counts[3] += over;
}
