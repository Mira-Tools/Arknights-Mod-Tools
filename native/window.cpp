#include "window.hpp"
#include "imports.hpp"
#include <commctrl.h>
#include <intrin.h>
#include <windowsx.h>
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <new>
#include <numeric>

#pragma comment(lib, "user32.lib")
#pragma comment(lib, "comctl32.lib")

// Dragging the window scales the picture and leaves the resolution chosen in
// the game alone. The engine's swap chain stretches to its window by itself,
// so all it takes is that the engine does not learn of the new size: the
// USER32 calls it measures the window and the pointer with answer in pixels of
// the picture, and so do the mouse messages.
//
// The engine gives its window a size through its own SetWindowPos import, and
// only for a resolution chosen in the game or a change of window mode. That
// call ends the scaling; any other change of size is only a scaled picture.
//
// A resolution that does not fit between the title bar and the taskbar, such as
// the screen's own, starts scaled: the engine would cut it down instead.
namespace ark {
namespace {
constexpr UINT_PTR subclassId = 0x51415257;
constexpr UINT stateChanged = 0x8000;  // SWP_STATECHANGED: minimized or restored
std::atomic_bool stopping = false;
std::atomic<HWND> activeWindow = nullptr, pendingWindow = nullptr;

std::atomic<decltype(&GetClientRect)> originalClientRect = &GetClientRect;
std::atomic<decltype(&ScreenToClient)> originalToClient = &ScreenToClient;
std::atomic<decltype(&ClientToScreen)> originalToScreen = &ClientToScreen;
std::atomic<decltype(&SetWindowPos)> originalPlace = &SetWindowPos;
std::atomic<decltype(&GetMonitorInfoW)> originalMonitor = &GetMonitorInfoW;
std::atomic_bool scalable = false;
std::atomic<ULONGLONG> renderSize = 0;  // 0 while the window has the size of the picture
std::atomic<SIZE(*)()> renderSource = nullptr;
EngineScreen engineScreen;  // published by renderSource

// What the window's thread is doing while the window gets its place.
enum class Handling { Nothing, DragEnd, DpiChange, Arranging } handling = Handling::Nothing;
struct Handles {
    const Handling before = handling;
    explicit Handles(Handling value) { handling = value; }
    ~Handles() { handling = before; }
};

struct SavedWindow { SIZE render{}, client{}; POINT position{}; bool placed = false; } saved;
std::filesystem::path savedFile;

struct WindowState {
    SIZE initial{};
    UINT_PTR timer = 0;
    bool dragging = false, minimized = false, compared = false;
};

bool empty(SIZE size) { return size.cx <= 0 || size.cy <= 0; }
bool same(SIZE left, SIZE right) { return left.cx == right.cx && left.cy == right.cy; }
SIZE rendered() {
    const auto value = renderSize.load();
    return {static_cast<LONG>(value >> 32), static_cast<LONG>(value & 0xffffffff)};
}
void setRendered(SIZE size) { renderSize.store(static_cast<ULONGLONG>(size.cx) << 32 | static_cast<ULONG>(size.cy)); }
bool windowed(HWND window) {
    const auto style = GetWindowLongPtrW(window, GWL_STYLE);
    return (style & WS_CAPTION) == WS_CAPTION && !(style & WS_CHILD) && !IsIconic(window);
}
SIZE clientSize(HWND window) {
    RECT client{};
    return originalClientRect.load()(window, &client) ? SIZE{client.right, client.bottom} : SIZE{};
}
SIZE frameSize(HWND window) {
    RECT outer{};
    GetWindowRect(window, &outer);
    const auto client = clientSize(window);
    return {outer.right - outer.left - client.cx, outer.bottom - outer.top - client.cy};
}
LONG scaledPixels(HWND window, int size) { return MulDiv(size, std::max(96u, GetDpiForWindow(window)), 96); }

// The view the engine has of its window.
bool scaled(HWND window, SIZE& render, SIZE& client) {
    if (!window || window != activeWindow.load()) return false;
    render = rendered();
    if (empty(render) || !windowed(window)) return false;
    client = clientSize(window);
    return !empty(client);
}
LONG floorDivide(LONGLONG value, LONG divisor) { return static_cast<LONG>(value >= 0 ? value / divisor : -((-value + divisor - 1) / divisor)); }
POINT toPicture(POINT point, SIZE render, SIZE client) {
    return {floorDivide(static_cast<LONGLONG>(point.x) * render.cx, client.cx), floorDivide(static_cast<LONGLONG>(point.y) * render.cy, client.cy)};
}
// Rounded up, so that the way back meets the same pixel of the picture.
POINT toWindow(POINT point, SIZE render, SIZE client) {
    return {-floorDivide(-static_cast<LONGLONG>(point.x) * client.cx, render.cx), -floorDivide(-static_cast<LONGLONG>(point.y) * client.cy, render.cy)};
}
bool isGameWindow(HWND window) {
    DWORD pid = 0; GetWindowThreadProcessId(window, &pid);
    if (pid != GetCurrentProcessId() || GetWindow(window, GW_OWNER) || (GetWindowLongPtrW(window, GWL_STYLE) & WS_CHILD)) return false;
    wchar_t name[64]{}; GetClassNameW(window, name, 64);
    return !wcscmp(name, L"UnityWndClass");
}
// The engine measures a new window before it chooses a size for it.
void adopt(HWND window) {
    if (!activeWindow.load() && !stopping.load() && isGameWindow(window)) attachWindowResize(window);
}
BOOL WINAPI pictureRect(HWND window, LPRECT rect) {
    adopt(window);
    const BOOL result = originalClientRect.load()(window, rect);
    SIZE render, client;
    if (result && scaled(window, render, client)) *rect = {0, 0, render.cx, render.cy};
    return result;
}
BOOL WINAPI screenToPicture(HWND window, LPPOINT point) {
    const BOOL result = originalToClient.load()(window, point);
    SIZE render, client;
    if (result && scaled(window, render, client)) *point = toPicture(*point, render, client);
    return result;
}
BOOL WINAPI pictureToScreen(HWND window, LPPOINT point) {
    SIZE render, client;
    if (!point || !scaled(window, render, client)) return originalToScreen.load()(window, point);
    POINT moved = toWindow(*point, render, client);
    const BOOL result = originalToScreen.load()(window, &moved);
    if (result) *point = moved;
    return result;
}
// From here on the window's size no longer reaches the engine.
bool beginScaling(HWND window) {
    if (renderSize.load()) return true;
    if (!scalable.load()) return false;
    SIZE size{};
    // A window as large as the screen may already differ from the picture.
    if (const auto source = renderSource.load()) size = source();
    if (empty(size)) size = clientSize(window);
    if (empty(size)) return false;
    setRendered(size);
    return true;
}
SIZE leastClient(HWND window) { return {scaledPixels(window, 320), scaledPixels(window, 180)}; }
SIZE largestClient() { return {GetSystemMetrics(SM_CXVIRTUALSCREEN), GetSystemMetrics(SM_CYVIRTUALSCREEN)}; }
// The smallest whole step that keeps the shape exactly, e.g. 16 x 9 for
// 1920 x 1080. Tools that read the window ask for precisely that shape.
SIZE shapeStep(SIZE shape) {
    const LONG divisor = std::gcd(shape.cx, shape.cy);
    const SIZE step{shape.cx / divisor, shape.cy / divisor};
    return step.cx <= 64 && step.cy <= 64 ? step : SIZE{};
}
bool keepsShape(SIZE shape, SIZE client) {
    const auto step = shapeStep(shape);
    if (!empty(step)) return static_cast<LONGLONG>(client.cx) * step.cy == static_cast<LONGLONG>(client.cy) * step.cx;
    const double ratio = static_cast<double>(shape.cx) / shape.cy;
    return std::abs(client.cx - client.cy * ratio) <= 1 + ratio;
}
SIZE shaped(SIZE shape, LONG length, bool isWidth, SIZE least, SIZE most) {
    if (const auto step = shapeStep(shape); !empty(step)) {
        const LONG low = std::max((least.cx + step.cx - 1) / step.cx, (least.cy + step.cy - 1) / step.cy);
        const LONG high = std::max(low, std::min(most.cx / step.cx, most.cy / step.cy));
        const auto count = static_cast<LONG>(std::lround(static_cast<double>(length) / (isWidth ? step.cx : step.cy)));
        const LONG kept = std::clamp(count, low, high);
        return {step.cx * kept, step.cy * kept};
    }
    const double ratio = static_cast<double>(shape.cx) / shape.cy;
    const double low = std::max<double>(least.cx, least.cy * ratio), high = std::max(low, std::min<double>(most.cx, most.cy * ratio));
    const double width = std::clamp(isWidth ? length : length * ratio, low, high);
    if (std::abs(width - shape.cx) < 3) return shape;
    return {static_cast<LONG>(std::lround(width)), static_cast<LONG>(std::lround(width / ratio))};
}

bool readSaved(const std::filesystem::path& file, SavedWindow& window) {
    std::ifstream stream(file);
    SavedWindow read;
    if (!(stream >> read.render.cx >> read.render.cy >> read.client.cx >> read.client.cy >> read.position.x >> read.position.y)) return false;
    for (const auto size : {read.render, read.client}) if (size.cx < 64 || size.cy < 64 || size.cx > 32768 || size.cy > 32768) return false;
    window = read;
    return true;
}
void rememberWindow(HWND window) {
    if (!renderSize.load()) return;
    const SIZE render = rendered(), client = clientSize(window);
    std::error_code ignored;
    if (same(render, client)) {
        // Dragged back to the size of the picture: nothing is scaled any more.
        renderSize.store(0);
        if (same(saved.render, render)) { saved = {}; if (!savedFile.empty()) std::filesystem::remove(savedFile, ignored); }
        return;
    }
    RECT outer{};
    GetWindowRect(window, &outer);
    saved = {render, client, {outer.left, outer.top}, true};
    if (savedFile.empty()) return;
    std::ofstream(savedFile, std::ios::trunc) << render.cx << ' ' << render.cy << ' ' << client.cx << ' ' << client.cy << ' ' << outer.left << ' ' << outer.top << '\n';
}
// Where a window of the picture's own size at `place` goes when it is shown
// scaled: as it was left for this resolution, or as large as the screen allows
// when the picture does not fit. False leaves it at the picture's size.
bool arrange(HWND window, RECT& place) {
    RECT edges{};
    if (!AdjustWindowRectExForDpi(&edges, static_cast<DWORD>(GetWindowLongPtrW(window, GWL_STYLE)), GetMenu(window) != nullptr,
        static_cast<DWORD>(GetWindowLongPtrW(window, GWL_EXSTYLE)), GetDpiForWindow(window))) return false;
    const SIZE frame{edges.right - edges.left, edges.bottom - edges.top};
    const SIZE render{place.right - place.left - frame.cx, place.bottom - place.top - frame.cy};
    if (render.cx <= 0 || render.cy <= 0) return false;
    const bool known = same(saved.render, render);
    RECT before{saved.position.x, saved.position.y, saved.position.x + saved.client.cx + frame.cx, saved.position.y + saved.client.cy + frame.cy};
    const auto screen = known && !saved.placed ? MonitorFromRect(&before, MONITOR_DEFAULTTONULL) : nullptr;
    MONITORINFO monitor{sizeof(monitor)};
    if (!originalMonitor.load()(screen ? screen : MonitorFromRect(&place, MONITOR_DEFAULTTONEAREST), &monitor)) return false;
    const auto& work = monitor.rcWork;
    // The resize border is not visible at the sides and the bottom.
    const LONG border = edges.right, width = work.right - work.left, height = work.bottom - work.top;
    SIZE client = saved.client;
    if (known) client = shaped(render, client.cx, true, leastClient(window),
        {std::min(client.cx, monitor.rcMonitor.right - monitor.rcMonitor.left), std::min(client.cy, monitor.rcMonitor.bottom - monitor.rcMonitor.top)});
    else {
        if (render.cx <= width && render.cy + frame.cy - border <= height) return false;
        // Every edge stays visible and can be dragged.
        client = shaped(render, height - frame.cy, false, leastClient(window), {width - frame.cx, height - frame.cy});
    }
    const SIZE size{client.cx + frame.cx, client.cy + frame.cy};
    POINT corner = saved.position;
    if (!screen) {
        // Around the same centre and inside the work area. A window too large
        // for it keeps its title bar there.
        corner.x = std::max(work.left - (size.cx > width ? border : 0), std::min((place.left + place.right - size.cx) / 2, work.right - size.cx));
        corner.y = std::max(work.top, std::min((place.top + place.bottom - size.cy) / 2, work.bottom - size.cy));
    }
    if (known) saved.placed = true;
    setRendered(render);
    place = {corner.x, corner.y, corner.x + size.cx, corner.y + size.cy};
    return true;
}
BOOL WINAPI placeWindow(HWND window, HWND after, int x, int y, int width, int height, UINT flags) {
    adopt(window);
    if (window == activeWindow.load() && !(flags & SWP_NOSIZE) && handling != Handling::DpiChange) {
        // After a drag the engine compares the picture with the screen and
        // would grow a small window that shows a large picture.
        if (handling == Handling::DragEnd && renderSize.load()) return TRUE;
        renderSize.store(0);
        RECT place{};
        if (flags & SWP_NOMOVE) GetWindowRect(window, &place);
        else { place.left = x; place.top = y; }
        place.right = place.left + width; place.bottom = place.top + height;
        if (scalable.load() && windowed(window) && arrange(window, place)) {
            x = place.left; y = place.top; width = place.right - place.left; height = place.bottom - place.top;
            // Coming from fullscreen the window still has its old frame, so
            // nothing may measure it again on the way.
            Handles scope(Handling::Arranging);
            return originalPlace.load()(window, after, x, y, width, height, flags & ~SWP_NOMOVE);
        }
    }
    return originalPlace.load()(window, after, x, y, width, height, flags);
}
// The engine cuts a resolution down to the room between title bar and taskbar.
// GetDisplayCoordinatesWithoutTaskBar asks for it, recognized by what follows
// its call: call GetUser32; cmp qword ptr [rax+20h],0.
bool asksForRoom(const BYTE* caller) {
    constexpr BYTE compare[] = {0x48, 0x83, 0x78, 0x20, 0x00};
    return caller[0] == 0xe8 && !std::memcmp(caller + 5, compare, sizeof(compare));
}
__declspec(noinline) BOOL WINAPI monitorInfo(HMONITOR monitor, LPMONITORINFO info) {
    const auto caller = static_cast<const BYTE*>(_ReturnAddress());
    const BOOL result = originalMonitor.load()(monitor, info);
    if (result && scalable.load() && asksForRoom(caller)) {
        // Room for the whole screen and a frame, around the same centre.
        const auto& screen = info->rcMonitor;
        auto& work = info->rcWork;
        const LONG x = (work.left + work.right) / 2, y = (work.top + work.bottom) / 2;
        const LONG width = (screen.right - screen.left) / 2 + 256, height = (screen.bottom - screen.top) / 2 + 256;
        work = {x - width, y - height, x + width, y + height};
    }
    return result;
}
// A window that came to the saved resolution without the engine placing it.
void restoreWindow(HWND window, const WindowState& state) {
    if (state.dragging || !scalable.load() || renderSize.load() || empty(saved.render) || !windowed(window) || !same(clientSize(window), saved.render)) return;
    if (const auto source = renderSource.load(); source && !same(source(), saved.render)) return;
    RECT place{};
    GetWindowRect(window, &place);
    if (!arrange(window, place)) return;
    Handles scope(Handling::Arranging);
    originalPlace.load()(window, nullptr, place.left, place.top, place.right - place.left, place.bottom - place.top, SWP_NOZORDER | SWP_NOACTIVATE);
}

// The engine starts with the size it had at last. A start without this runtime
// cuts a large resolution down and leaves that size behind, while the settings
// still name the whole one. Once per window the engine is told to use it.
void compareChosen(HWND window, WindowState& state) {
    if (state.compared || state.dragging || !scalable.load() || !windowed(window) || !renderSource.load()) return;
    const SIZE size = engineScreen.size();
    if (empty(size)) return;
    state.compared = true;
    if (!engineScreen.chosen || !engineScreen.choose) return;
    const SIZE chosen = engineScreen.chosen();
    if (!empty(chosen) && !same(chosen, size)) engineScreen.choose(chosen);
}

void enableFrame(HWND window) {
    if (!windowed(window)) return;
    auto style = GetWindowLongPtrW(window, GWL_STYLE);
    if (style & WS_THICKFRAME) return;
    const auto client = clientSize(window);
    if (empty(client)) return;
    // Preserve the render area when adding the wider resize border.
    RECT outer{0, 0, client.cx, client.cy};
    if (!AdjustWindowRectExForDpi(&outer, static_cast<DWORD>(style | WS_THICKFRAME), GetMenu(window) != nullptr,
        static_cast<DWORD>(GetWindowLongPtrW(window, GWL_EXSTYLE)), GetDpiForWindow(window))) return;
    SetWindowLongPtrW(window, GWL_STYLE, style | WS_THICKFRAME);
    originalPlace.load()(window, nullptr, 0, 0, outer.right - outer.left, outer.bottom - outer.top,
        SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
}
// Windows keeps three pixels at the top of a title bar for resizing, and most
// of the other borders lies outside of what is visible. Every edge gets a strip
// that can be hit, also when the window reaches the edges of the screen.
LRESULT hitEdge(HWND window, POINT point, LRESULT hit) {
    RECT outer{};
    POINT origin{};
    if (!GetWindowRect(window, &outer) || !PtInRect(&outer, point) || !originalToScreen.load()(window, &origin)) return hit;
    const auto client = clientSize(window);
    const bool button = hit == HTCLOSE || hit == HTMINBUTTON || hit == HTMAXBUTTON || hit == HTHELP;
    const LONG inside = scaledPixels(window, 4), title = scaledPixels(window, button ? 4 : 8), corner = scaledPixels(window, 20);
    bool left = point.x < origin.x + inside, right = point.x >= origin.x + client.cx - inside;
    bool top = point.y < outer.top + title, bottom = point.y >= origin.y + client.cy - inside;
    if (!left && !right && !top && !bottom) return hit;
    if (top || bottom) {
        left = left || point.x < origin.x + corner;
        right = !left && (right || point.x >= origin.x + client.cx - corner);
    }
    if (left || right) {
        top = top || point.y < outer.top + corner;
        bottom = !top && (bottom || point.y >= origin.y + client.cy - corner);
    }
    if (top) return left ? HTTOPLEFT : right ? HTTOPRIGHT : HTTOP;
    if (bottom) return left ? HTBOTTOMLEFT : right ? HTBOTTOMRIGHT : HTBOTTOM;
    return left ? HTLEFT : HTRIGHT;
}
bool isEdge(WPARAM hit) { return hit >= HTLEFT && hit <= HTBOTTOMRIGHT; }
void constrain(HWND window, const WindowState& state, WPARAM edge, RECT& rect) {
    const SIZE shape = renderSize.load() ? rendered() : state.initial;
    if (empty(shape) || edge < WMSZ_LEFT || edge > WMSZ_BOTTOMRIGHT) return;
    const auto frame = frameSize(window);
    const LONG width = std::max(1L, rect.right - rect.left - frame.cx), height = std::max(1L, rect.bottom - rect.top - frame.cy);
    const bool horizontal = edge == WMSZ_LEFT || edge == WMSZ_RIGHT, vertical = edge == WMSZ_TOP || edge == WMSZ_BOTTOM;
    const double ratio = static_cast<double>(shape.cx) / shape.cy;
    const bool useWidth = horizontal || (!vertical && std::abs(width - state.initial.cx) >= std::abs(height - state.initial.cy) * ratio);
    const auto client = shaped(shape, useWidth ? width : height, useWidth, leastClient(window), largestClient());
    const LONG outerWidth = client.cx + frame.cx, outerHeight = client.cy + frame.cy;
    if (edge == WMSZ_LEFT || edge == WMSZ_TOPLEFT || edge == WMSZ_BOTTOMLEFT) rect.left = rect.right - outerWidth;
    else rect.right = rect.left + outerWidth;
    if (edge == WMSZ_TOP || edge == WMSZ_TOPLEFT || edge == WMSZ_TOPRIGHT) rect.top = rect.bottom - outerHeight;
    else rect.bottom = rect.top + outerHeight;
}
// Sizes that come from neither a drag nor the engine: another screen's density
// or another program.
void keepShape(HWND window, WINDOWPOS& place) {
    const auto frame = frameSize(window);
    const SIZE shape = rendered(), client{place.cx - frame.cx, place.cy - frame.cy};
    if (empty(client) || keepsShape(shape, client)) return;
    auto size = shaped(shape, client.cx, true, leastClient(window), largestClient());
    if (size.cy > client.cy) size = shaped(shape, client.cy, false, leastClient(window), largestClient());
    place.cx = size.cx + frame.cx;
    place.cy = size.cy + frame.cy;
}
LRESULT CALLBACK resizeProc(HWND window, UINT message, WPARAM wParam, LPARAM lParam, UINT_PTR id, DWORD_PTR data) {
    auto& state = *reinterpret_cast<WindowState*>(data);
    if (message == WM_NCDESTROY) {
        if (state.timer) KillTimer(window, state.timer);
        RemoveWindowSubclass(window, resizeProc, id);
        HWND expected = window;
        if (activeWindow.compare_exchange_strong(expected, nullptr)) renderSize.store(0);
        delete &state;
        return DefSubclassProc(window, message, wParam, lParam);
    }
    if (stopping.load()) return DefSubclassProc(window, message, wParam, lParam);
    if (message == WM_TIMER && wParam == state.timer) { enableFrame(window); restoreWindow(window, state); compareChosen(window, state); return 0; }
    if (message == WM_STYLECHANGING && wParam == static_cast<WPARAM>(GWL_STYLE)) {
        auto result = DefSubclassProc(window, message, wParam, lParam);
        auto& style = *reinterpret_cast<STYLESTRUCT*>(lParam);
        if ((style.styleNew & WS_CAPTION) == WS_CAPTION && !(style.styleNew & WS_CHILD)) style.styleNew |= WS_THICKFRAME;
        return result;
    }
    if (message == WM_SIZE && wParam == SIZE_MINIMIZED) state.minimized = true;
    if (!windowed(window)) return DefSubclassProc(window, message, wParam, lParam);
    if (message >= WM_MOUSEFIRST && message <= WM_MOUSELAST && message != WM_MOUSEWHEEL && message != WM_MOUSEHWHEEL) {
        SIZE render, client;
        if (scaled(window, render, client)) {
            const auto point = toPicture({GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)}, render, client);
            lParam = MAKELPARAM(point.x, point.y);
        }
        return DefSubclassProc(window, message, wParam, lParam);
    }
    switch (message) {
    case WM_NCHITTEST: {
        const auto hit = hitEdge(window, {GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)}, DefWindowProcW(window, message, wParam, lParam));
        if (isEdge(hit)) return hit;
        break;
    }
    case WM_SETCURSOR:
        if (isEdge(LOWORD(lParam))) return DefWindowProcW(window, message, wParam, lParam);
        break;
    case WM_NCLBUTTONDBLCLK:
        // Windows would stretch the window over the height of the screen.
        if (isEdge(wParam)) return 0;
        break;
    case WM_SYSCOMMAND:
        // The engine refuses this one for a window as large as the screen.
        if ((wParam & 0xfff0) == SC_SIZE) return DefWindowProcW(window, message, wParam, lParam);
        break;
    case WM_ENTERSIZEMOVE:
        state.initial = clientSize(window);
        state.dragging = true;
        break;
    case WM_EXITSIZEMOVE: {
        state.dragging = false;
        LRESULT result;
        { Handles scope(Handling::DragEnd); result = DefSubclassProc(window, message, wParam, lParam); }
        rememberWindow(window);
        return result;
    }
    case WM_SIZING: {
        auto proposed = *reinterpret_cast<RECT*>(lParam);
        // The engine would note a new resolution here.
        if (!beginScaling(window)) DefSubclassProc(window, message, wParam, lParam);
        constrain(window, state, wParam, proposed);
        *reinterpret_cast<RECT*>(lParam) = proposed;
        return TRUE;
    }
    case WM_DPICHANGED: {
        beginScaling(window);
        Handles scope(Handling::DpiChange);
        return DefSubclassProc(window, message, wParam, lParam);
    }
    case WM_WINDOWPOSCHANGING: {
        auto& place = *reinterpret_cast<WINDOWPOS*>(lParam);
        if (renderSize.load() && handling != Handling::Arranging && !(place.flags & (SWP_NOSIZE | stateChanged))) keepShape(window, place);
        break;
    }
    case WM_SIZE:
        if (renderSize.load()) {
            const auto render = rendered();
            // The engine only has to hear that its window is back.
            if (!state.minimized) return DefWindowProcW(window, message, wParam, lParam);
            lParam = MAKELPARAM(render.cx, render.cy);
        }
        state.minimized = false;
        break;
    case WM_GETMINMAXINFO: {
        auto result = DefSubclassProc(window, message, wParam, lParam);
        const SIZE shape = renderSize.load() ? rendered() : state.dragging ? state.initial : clientSize(window);
        if (!empty(shape)) {
            const auto frame = frameSize(window), least = shaped(shape, 0, true, leastClient(window), largestClient()), most = largestClient();
            auto& limits = *reinterpret_cast<MINMAXINFO*>(lParam);
            limits.ptMinTrackSize = {least.cx + frame.cx, least.cy + frame.cy};
            // Unity's fixed-window build can report the original resolution as
            // its maximum. Replace that constraint for interactive sizing.
            limits.ptMaxTrackSize = {most.cx + frame.cx, most.cy + frame.cy};
        }
        return result;
    }
    }
    return DefSubclassProc(window, message, wParam, lParam);
}
LRESULT CALLBACK installHook(int code, WPARAM wParam, LPARAM lParam) {
    if (code >= 0 && !stopping.load()) {
        const auto& message = *reinterpret_cast<CWPSTRUCT*>(lParam);
        if (message.hwnd == pendingWindow.load()) attachWindowResize(message.hwnd);
    }
    return CallNextHookEx(nullptr, code, wParam, lParam);
}
BOOL CALLBACK findWindow(HWND window, LPARAM parameter) {
    if (!IsWindowVisible(window) || !isGameWindow(window)) return TRUE;
    *reinterpret_cast<HWND*>(parameter) = window;
    return FALSE;
}
DWORD WINAPI watchWindows(void*) {
    // The imports first: through them the engine hands over its window itself,
    // before it chooses the first resolution.
    for (int attempt = 0; !stopping.load(); ++attempt) {
        if (!scalable.load()) if (const auto unity = GetModuleHandleW(L"UnityPlayer.dll")) scaleModuleWindow(unity);
        if (!activeWindow.load()) {
            HWND window = nullptr;
            EnumWindows(findWindow, reinterpret_cast<LPARAM>(&window));
            if (window) {
                pendingWindow.store(window);
                // The callback executes on Unity's window thread. Comctl32
                // subclass helpers must never be called from this worker.
                // No module: a session registers only a few dozen hook DLLs
                // until its user signs out, then refuses every other one.
                auto hook = SetWindowsHookExW(WH_CALLWNDPROC, installHook, nullptr, GetWindowThreadProcessId(window, nullptr));
                if (hook) {
                    DWORD_PTR result = 0;
                    SendMessageTimeoutW(window, WM_NULL, 0, 0, SMTO_ABORTIFHUNG | SMTO_BLOCK, 1000, &result);
                    UnhookWindowsHookEx(hook);
                }
                pendingWindow.store(nullptr);
            }
        }
        Sleep(scalable.load() || attempt > 1000 ? 1000 : 10);
    }
    return 0;
}
}
bool attachWindowResize(HWND window) {
    if (GetWindowThreadProcessId(window, nullptr) != GetCurrentThreadId()) return false;
    DWORD_PTR existing = 0;
    if (GetWindowSubclass(window, resizeProc, subclassId, &existing)) return true;
    auto state = new(std::nothrow) WindowState;
    if (!state) return false;
    if (!SetWindowSubclass(window, resizeProc, subclassId, reinterpret_cast<DWORD_PTR>(state))) { delete state; return false; }
    renderSize.store(0);
    activeWindow.store(window);
    enableFrame(window);
    state->timer = SetTimer(window, reinterpret_cast<UINT_PTR>(state), 1000, nullptr);
    return true;
}
bool scaleModuleWindow(HMODULE module) {
    // The size comes last: before it nothing is scaled and the others only forward.
    const bool hooked = hookImport(module, "ScreenToClient", &screenToPicture, originalToClient) &&
        hookImport(module, "ClientToScreen", &pictureToScreen, originalToScreen) &&
        hookImport(module, "SetWindowPos", &placeWindow, originalPlace) &&
        hookImport(module, "GetClientRect", &pictureRect, originalClientRect);
    // Without this one a resolution larger than the room is cut down as before.
    if (hooked) hookImport(module, "GetMonitorInfoW", &monitorInfo, originalMonitor);
    scalable.store(hooked);
    return hooked;
}
void setEngineScreen(const EngineScreen& screen) {
    engineScreen = screen;
    renderSource.store(screen.size);
}
SIZE chosenResolution(const std::string& settings) {
    const auto start = settings.find("\"resolutionSetting\":{");
    if (start == std::string::npos) return {};
    const auto entry = settings.substr(start, settings.find('}', start) - start);
    const auto number = [&](const char* name) {
        const auto key = std::string("\"") + name + "\":";
        const auto at = entry.find(key);
        return at == std::string::npos ? -1L : std::strtol(entry.c_str() + at + key.size(), nullptr, 10);
    };
    const SIZE size{number("width"), number("height")};
    if (size.cx < 640 || size.cy < 480 || size.cx > 16384 || size.cy > 16384 || number("isFullScreen") != 0 || number("isBorderless") != 0) return {};
    return size;
}
WindowScaling windowScaling() {
    const auto window = activeWindow.load();
    return {scalable.load(), rendered(), window ? clientSize(window) : SIZE{}};
}
bool startWindowResize(const std::filesystem::path& file) {
    savedFile = file;
    readSaved(file, saved);
    auto thread = CreateThread(nullptr, 0, watchWindows, nullptr, 0, nullptr);
    if (!thread) return false;
    CloseHandle(thread);
    return true;
}
void stopWindowResize() { stopping.store(true); }
}
