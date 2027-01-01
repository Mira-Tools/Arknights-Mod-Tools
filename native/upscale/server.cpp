// ArkUpscale.exe: one process owns the graphics device for every worker that wants pictures enlarged.
//
//   ArkUpscale --models <folder> [--cache <file>] [--device <index>|cpu] [--memory <MB>] [--pipe <name>]
//
// Without --pipe it serves standard input and output. With it, any number of clients connect to \\.\pipe\<name>, and the
// process ends when its standard input closes, so it never outlives the one that started it. Little endian, both ways:
//
//   request   u32 'ARKQ', id, kind (1 enlarge, 2 BC7, 3 describe), width, height, scale, mode, alpha, format (0 RGBA8, 1 BC7),
//             flip, regions, 0; then 16 bytes per region; then width * height * 4 bytes, top row first
//   response  u32 'ARKR', id, i32 status, u32 size; then size bytes
//             status 0: the pixels or blocks; -1: why not, UTF-8; 2: percent done, 4 bytes, any number before the last one
//
// flip writes the bottom row first, as Unity stores it. A client that closes its end cancels what it asked for.
#include "ark_upscale.h"

#include <windows.h>
#include <fcntl.h>
#include <io.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {
struct Request { uint32_t magic, id, kind; int32_t width, height, scale, mode, alpha, format, flip, regions, zero; };
struct Response { uint32_t magic, id; int32_t status; uint32_t size; };
constexpr uint32_t asked = 0x514B5241, answered = 0x524B5241; // "ARKQ", "ARKR"

std::string models, cache;
int32_t device = ARK_DEVICE_AUTO, memory = 0;

// The engine and its graphics memory exist while there is work, and for half a minute after.
std::mutex engine_lock;
std::shared_ptr<ark_upscaler> engine;
std::atomic<int64_t> last_use{0};
int64_t now() { return std::chrono::duration_cast<std::chrono::seconds>(std::chrono::steady_clock::now().time_since_epoch()).count(); }
std::shared_ptr<ark_upscaler> acquire() {
    std::lock_guard lock(engine_lock);
    last_use = now();
    if (!engine) {
        const ark_config config{models.c_str(), cache.empty() ? nullptr : cache.c_str(), device, 0, memory, 0};
        if (auto* created = ark_create(&config)) {
            engine.reset(created, ark_destroy);
            // Without a graphics device this takes all processors.
            if (ark_info info; !ark_describe(created, &info) && !info.vulkan) SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS);
        }
    }
    return engine;
}
void idle() {
    for (;;) {
        std::this_thread::sleep_for(std::chrono::seconds(5));
        std::lock_guard lock(engine_lock);
        if (engine && engine.use_count() == 1 && now() - last_use > 30) engine.reset();
    }
}

struct Stream {
    HANDLE in, out;
    bool read(void* data, size_t size) const {
        for (auto* p = static_cast<char*>(data); size;) {
            DWORD done = 0;
            if (!ReadFile(in, p, DWORD(std::min<size_t>(size, 1 << 24)), &done, nullptr) || !done) return false;
            p += done; size -= done;
        }
        return true;
    }
    bool write(const void* data, size_t size) const {
        for (auto* p = static_cast<const char*>(data); size;) {
            DWORD done = 0;
            if (!WriteFile(out, p, DWORD(std::min<size_t>(size, 1 << 24)), &done, nullptr) || !done) return false;
            p += done; size -= done;
        }
        return true;
    }
    bool answer(uint32_t id, int status, const void* data, size_t size) const {
        const Response r{answered, id, status, uint32_t(size)};
        return write(&r, sizeof r) && write(data, size);
    }
    bool fail(uint32_t id, const std::string& why) const { return answer(id, ARK_FAILED, why.data(), why.size()); }
};

struct Progress { const Stream* stream; uint32_t id; int32_t last; };
int report(void* user, int32_t done, int32_t) {
    auto& p = *static_cast<Progress*>(user);
    if (done == p.last) return 0;
    p.last = done;
    return !p.stream->answer(p.id, 2, &done, sizeof done);
}

std::string describe(ark_upscaler* e) {
    ark_info info;
    if (ark_describe(e, &info)) return {};
    std::string name;
    for (const char c : std::string(info.device)) { if (c == '"' || c == '\\') name += '\\'; name += c; }
    char text[512];
    snprintf(text, sizeof text, "{\"device\":\"%s\",\"vulkan\":%s,\"fp16\":%s,\"tiles\":[%d,%d],\"budgetMb\":%d,\"threads\":%d}", name.c_str(),
        info.vulkan ? "true" : "false", info.fp16 ? "true" : "false", info.tile[0], info.tile[1], info.budget_mb, info.threads);
    return text;
}

// False: the other end is gone or does not speak the protocol.
bool serve_one(const Stream& stream) {
    Request q;
    if (!stream.read(&q, sizeof q) || q.magic != asked) return false;
    const bool sizes = q.kind == 3 || (q.width > 0 && q.height > 0 && q.width <= 16384 && q.height <= 16384 && int64_t(q.width) * q.height <= 8192 * 8192 && q.regions >= 0 && q.regions <= 65536);
    if (!sizes) return stream.fail(q.id, "Invalid sizes"), false;
    std::vector<ark_rect> regions(q.kind == 3 ? 0 : q.regions);
    std::vector<uint8_t> pixels(q.kind == 3 ? 0 : size_t(q.width) * q.height * 4);
    if (!stream.read(regions.data(), regions.size() * sizeof(ark_rect)) || !stream.read(pixels.data(), pixels.size())) return false;
    const auto e = acquire();
    if (!e) return stream.fail(q.id, ark_error());
    if (q.kind == 3) { const auto text = describe(e.get()); return text.empty() ? stream.fail(q.id, ark_error()) : stream.answer(q.id, ARK_OK, text.data(), text.size()); }
    int w = q.width, h = q.height;
    if (q.kind == 1) {
        if (q.scale != 2 && q.scale != 4) return stream.fail(q.id, "Invalid scale");
        if (int64_t(w) * h * q.scale * q.scale > 8192 * 8192) return stream.fail(q.id, "The result would be too large");
        std::vector<uint8_t> large(pixels.size() * q.scale * q.scale);
        Progress progress{&stream, q.id, -1};
        const ark_job job{pixels.data(), large.data(), w, h, 0, 0, q.scale, q.mode, q.alpha, q.regions, regions.data(), report, &progress};
        const int result = ark_upscale(e.get(), &job);
        last_use = now();
        if (result) return result != ARK_CANCELLED && stream.fail(q.id, ark_error());
        pixels = std::move(large);
        w *= q.scale; h *= q.scale;
    } else if (q.kind != 2) return stream.fail(q.id, "Unknown request");
    const int row = w * 4;
    if (q.kind == 2 || q.format == 1) {
        std::vector<uint8_t> blocks(size_t(w) * h);
        const int result = ark_encode_bc7(e.get(), pixels.data() + (q.flip ? size_t(h - 1) * row : 0), w, h, q.flip ? -row : row, blocks.data());
        last_use = now();
        return result ? stream.fail(q.id, ark_error()) : stream.answer(q.id, ARK_OK, blocks.data(), blocks.size());
    }
    if (q.flip) for (int y = 0; y < h / 2; ++y) std::swap_ranges(pixels.begin() + size_t(y) * row, pixels.begin() + size_t(y + 1) * row, pixels.begin() + size_t(h - 1 - y) * row);
    return stream.answer(q.id, ARK_OK, pixels.data(), pixels.size());
}
void serve(const Stream& stream) {
    try { while (serve_one(stream)) {} }
    catch (const std::bad_alloc&) {}
}

// Whatever else draws comes first: a game that runs keeps its frame rate.
void step_back() {
    using Schedule = LONG(WINAPI*)(HANDLE, int);
    if (const auto set = reinterpret_cast<Schedule>(GetProcAddress(LoadLibraryW(L"gdi32.dll"), "D3DKMTSetProcessSchedulingPriorityClass"))) set(GetCurrentProcess(), 1); // below normal
}

std::string narrow(const wchar_t* text) {
    std::string out(WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0, nullptr, nullptr), 0);
    WideCharToMultiByte(CP_UTF8, 0, text, -1, out.data(), int(out.size()), nullptr, nullptr);
    out.pop_back();
    return out;
}
} // namespace

int wmain(int count, wchar_t** arguments) {
    std::wstring pipe;
    for (int i = 1; i + 1 < count; i += 2) {
        const std::wstring key = arguments[i];
        const wchar_t* value = arguments[i + 1];
        if (key == L"--models") models = narrow(value);
        else if (key == L"--cache") cache = narrow(value);
        else if (key == L"--device") device = wcscmp(value, L"cpu") ? _wtoi(value) : ARK_DEVICE_CPU;
        else if (key == L"--memory") memory = _wtoi(value);
        else if (key == L"--pipe") pipe = value;
    }
    if (models.empty()) { fputs("ArkUpscale --models <folder> [--cache <file>] [--device <index>|cpu] [--memory <MB>] [--pipe <name>]\n", stderr); return 2; }
    step_back();
    const HANDLE input = GetStdHandle(STD_INPUT_HANDLE), output = GetStdHandle(STD_OUTPUT_HANDLE);
    std::thread(idle).detach();
    if (pipe.empty()) serve({input, output});
    else {
        pipe = L"\\\\.\\pipe\\" + pipe;
        bool first = true;
        std::thread([pipe, first]() mutable {
            for (;; first = false) {
                const HANDLE end = CreateNamedPipeW(pipe.c_str(), PIPE_ACCESS_DUPLEX | (first ? FILE_FLAG_FIRST_PIPE_INSTANCE : 0), PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                    PIPE_UNLIMITED_INSTANCES, 1 << 20, 1 << 20, 0, nullptr);
                if (end == INVALID_HANDLE_VALUE) { fputs("The pipe could not be created\n", stderr); ExitProcess(1); }
                if (first) { fputs("ready\n", stdout); fflush(stdout); }
                if (!ConnectNamedPipe(end, nullptr) && GetLastError() != ERROR_PIPE_CONNECTED) { CloseHandle(end); continue; }
                std::thread([end] { serve({end, end}); FlushFileBuffers(end); DisconnectNamedPipe(end); CloseHandle(end); }).detach();
            }
        }).detach();
        char ignored[256];
        for (DWORD got = 0; ReadFile(input, ignored, sizeof ignored, &got, nullptr) && got;) {}
    }
    fflush(nullptr); // the driver cleans up faster than we would
    TerminateProcess(GetCurrentProcess(), 0);
}
