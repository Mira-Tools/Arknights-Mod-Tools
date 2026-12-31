// UnityPlayer.dll of the stand-in for the game: it creates its window, picks a
// resolution and, like the engine on a full screen, refuses to be resized. The
// built ArkRuntime.dll is injected into it by window_host.cpp.
#include <windows.h>
#include <cstdio>
#include <stdexcept>

#pragma comment(lib, "user32.lib")

namespace {
HWND window;
int began = 0, sizes = 0, sizings = 0;
void require(bool value, const char* message) { if (!value) throw std::runtime_error(message); }
LRESULT CALLBACK engine(HWND target, UINT message, WPARAM wParam, LPARAM lParam) {
    if (message == WM_SIZE) ++sizes;
    if (message == WM_SIZING) ++sizings;
    if (message == WM_ENTERSIZEMOVE) { ++began; PostMessageW(target, WM_KEYDOWN, VK_ESCAPE, 0); }
    if (message == WM_SYSCOMMAND && (wParam & 0xfff0) == SC_SIZE) return 0;
    if (message == WM_NCHITTEST) {
        const auto hit = DefWindowProcW(target, message, wParam, lParam);
        return hit >= HTLEFT && hit <= HTBOTTOMRIGHT ? HTBORDER : hit;
    }
    return DefWindowProcW(target, message, wParam, lParam);
}
SIZE picture() { RECT client{}; GetClientRect(window, &client); return {client.right, client.bottom}; }
SIZE shown() { WINDOWINFO info{sizeof(info)}; GetWindowInfo(window, &info); return {info.rcClient.right - info.rcClient.left, info.rcClient.bottom - info.rcClient.top}; }
bool is(SIZE size, LONG width, LONG height) { return size.cx == width && size.cy == height; }
void choose(LONG width, LONG height) {
    RECT rect{0, 0, width, height};
    AdjustWindowRectExForDpi(&rect, static_cast<DWORD>(GetWindowLongPtrW(window, GWL_STYLE)), FALSE, 0, GetDpiForWindow(window));
    SetWindowPos(window, HWND_TOP, 0, 0, rect.right - rect.left, rect.bottom - rect.top, SWP_NOACTIVATE | SWP_NOCOPYBITS | SWP_SHOWWINDOW);
}
void run() {
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    Sleep(1000);  // the engine loads before it creates its window
    WNDCLASSW klass{}; klass.lpfnWndProc = engine; klass.lpszClassName = L"UnityWndClass"; klass.hInstance = GetModuleHandleW(nullptr);
    require(RegisterClassW(&klass) != 0, "class registration failed");
    window = CreateWindowExW(0, klass.lpszClassName, L"Arknights stand-in", WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX, 0, 0, 640, 480, nullptr, nullptr, klass.hInstance, nullptr);
    require(window != nullptr, "window creation failed");
    MONITORINFO monitor{sizeof(monitor)};
    require(GetMonitorInfoW(MonitorFromWindow(window, MONITOR_DEFAULTTONEAREST), &monitor), "no screen");
    const auto& work = monitor.rcWork;
    const LONG width = monitor.rcMonitor.right - monitor.rcMonitor.left, height = monitor.rcMonitor.bottom - monitor.rcMonitor.top;
    picture();
    require(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME, "the runtime did not take the window over");
    POINT origin{}; ClientToScreen(window, &origin); ScreenToClient(window, &origin);
    require(!origin.x && !origin.y, "the way to the screen and back failed");

    sizes = sizings = 0;
    choose(width, height);
    RECT outer{}; GetWindowRect(window, &outer);
    require(is(picture(), width, height), "the screen's resolution was not kept");
    require(outer.left >= work.left && outer.top >= work.top && outer.right <= work.right && outer.bottom <= work.bottom, "an edge lies outside of the work area");
    const LONG middleX = (outer.left + outer.right) / 2, middleY = (outer.top + outer.bottom) / 2, side = 12;
    const struct { LONG x, y; LRESULT hit; } edges[] = {
        {outer.left + side, middleY, HTLEFT}, {outer.right - 1 - side, middleY, HTRIGHT}, {middleX, outer.top + 5, HTTOP}, {middleX, outer.bottom - 1 - side, HTBOTTOM},
        {outer.left + side, outer.top + 5, HTTOPLEFT}, {outer.right - 1 - side, outer.top + 5, HTTOPRIGHT},
        {outer.left + side, outer.bottom - 1 - side, HTBOTTOMLEFT}, {outer.right - 1 - side, outer.bottom - 1 - side, HTBOTTOMRIGHT}};
    for (const auto& edge : edges) {
        const auto point = MAKELPARAM(edge.x, edge.y);
        require(SendMessageW(window, WM_NCHITTEST, 0, point) == edge.hit, "an edge cannot be hit");
        began = 0;
        SendMessageW(window, WM_SYSCOMMAND, SC_SIZE | (edge.hit - HTLEFT + WMSZ_LEFT), point);
        require(began == 1, "the engine still refuses to be resized");
    }
    const auto before = shown();
    SendMessageW(window, WM_ENTERSIZEMOVE, 0, 0);
    GetWindowRect(window, &outer);
    RECT rect = outer; rect.left += width / 4; rect.top += height / 4;
    SendMessageW(window, WM_SIZING, WMSZ_TOPLEFT, reinterpret_cast<LPARAM>(&rect));
    MoveWindow(window, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, TRUE);
    SendMessageW(window, WM_EXITSIZEMOVE, 0, 0);
    require(shown().cx < before.cx && is(picture(), width, height) && !sizes && !sizings, "dragging changed the resolution");
    choose(960, 540);
    require(is(picture(), 960, 540) && is(shown(), 960, 540), "a smaller resolution was scaled");
    DestroyWindow(window);
}
}
extern "C" __declspec(dllexport) int UnityMain() {
    char message[256] = "passed";
    int result = 0;
    try { run(); } catch (const std::exception& error) { strncpy_s(message, error.what(), _TRUNCATE); result = 1; }
    DWORD written = 0;
    WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), message, static_cast<DWORD>(strlen(message)), &written, nullptr);
    return result;
}
