#include "../native/window.hpp"
#include <cmath>
#include <cstring>
#include <fstream>
#include <iostream>
#include <stdexcept>

void require(bool value, const char* message) { if (!value) throw std::runtime_error(message); }
LRESULT CALLBACK fixedWindow(HWND window, UINT message, WPARAM wParam, LPARAM lParam) {
    if (message == WM_GETMINMAXINFO) {
        auto info = reinterpret_cast<MINMAXINFO*>(lParam);
        info->ptMinTrackSize = info->ptMaxTrackSize = {1280, 720};
        return 0;
    }
    if (message == WM_SIZING) { GetWindowRect(window, reinterpret_cast<RECT*>(lParam)); return TRUE; }
    return DefWindowProcW(window, message, wParam, lParam);
}
void setClient(HWND window, LONG width, LONG height) {
    RECT rect{0, 0, width, height};
    require(AdjustWindowRectExForDpi(&rect, static_cast<DWORD>(GetWindowLongPtrW(window, GWL_STYLE)), FALSE, 0, GetDpiForWindow(window)), "frame calculation failed");
    SetWindowPos(window, nullptr, 100, 100, rect.right - rect.left, rect.bottom - rect.top, SWP_NOZORDER | SWP_NOACTIVATE);
}

// Stands in for the engine: it measures its window and the pointer through this
// program's own imports, which scaleModuleWindow patches as it does Unity's.
struct Engine { int sizes = 0, sizings = 0, dragEnds = 0; SIZE size{}; POINT click{}, clickOnScreen{}; bool fills = false; } engine;
SIZE engineClient(HWND window) { RECT client{}; GetClientRect(window, &client); return {client.right, client.bottom}; }
SIZE realClient(HWND window) { WINDOWINFO info{sizeof(info)}; GetWindowInfo(window, &info); return {info.rcClient.right - info.rcClient.left, info.rcClient.bottom - info.rcClient.top}; }
bool is(SIZE size, LONG width, LONG height) { return size.cx == width && size.cy == height; }
LRESULT CALLBACK engineWindow(HWND window, UINT message, WPARAM wParam, LPARAM lParam) {
    if (message == WM_SIZE && wParam != SIZE_MINIMIZED) { ++engine.sizes; engine.size = {LOWORD(lParam), HIWORD(lParam)}; }
    if (message == WM_SIZING) { ++engine.sizings; return TRUE; }
    if (message == WM_LBUTTONDOWN) {
        engine.click = engine.clickOnScreen = {static_cast<short>(LOWORD(lParam)), static_cast<short>(HIWORD(lParam))};
        ClientToScreen(window, &engine.clickOnScreen);
        return 0;
    }
    if (message == WM_EXITSIZEMOVE) {
        ++engine.dragEnds;
        // What Unity does for a picture larger than the screen's work area.
        if (engine.fills) SetWindowPos(window, nullptr, 0, 0, 3000, 1700, SWP_NOZORDER | SWP_NOACTIVATE);
    }
    if (message == WM_DPICHANGED) {
        const auto& rect = *reinterpret_cast<RECT*>(lParam);
        SetWindowPos(window, nullptr, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, SWP_NOZORDER | SWP_NOACTIVATE);
    }
    if (message == WM_NCHITTEST && engine.fills) return HTBORDER;
    return DefWindowProcW(window, message, wParam, lParam);
}
// The messages and the move Windows makes for a drag of one edge.
void drag(HWND window, WPARAM edge, LONG dx, LONG dy) {
    SendMessageW(window, WM_ENTERSIZEMOVE, 0, 0);
    RECT rect{}; GetWindowRect(window, &rect);
    if (edge == WMSZ_LEFT || edge == WMSZ_TOPLEFT || edge == WMSZ_BOTTOMLEFT) rect.left -= dx;
    else if (edge != WMSZ_TOP && edge != WMSZ_BOTTOM) rect.right += dx;
    if (edge == WMSZ_TOP || edge == WMSZ_TOPLEFT || edge == WMSZ_TOPRIGHT) rect.top -= dy;
    else if (edge != WMSZ_LEFT && edge != WMSZ_RIGHT) rect.bottom += dy;
    require(SendMessageW(window, WM_SIZING, edge, reinterpret_cast<LPARAM>(&rect)) == TRUE, "resize message not handled");
    MoveWindow(window, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, TRUE);
    SendMessageW(window, WM_EXITSIZEMOVE, 0, 0);
}
// Asks for the monitor the way GetDisplayCoordinatesWithoutTaskBar does: what
// follows the call is how that one place in the engine is told from others.
RECT room(HMONITOR monitor, bool asEngine) {
    static void* target[5]{};
    const BYTE code[] = {
        0x48, 0x83, 0xec, 0x28,              // sub rsp, 28h
        0xff, 0x15, 0x12, 0, 0, 0,           // call qword ptr [GetMonitorInfoW]
        0xe8, 0x17, 0, 0, 0,                 // call the function below
        0x48, 0x83, 0x78, 0x20, 0x00,        // cmp qword ptr [rax+20h], 0
        0x48, 0x83, 0xc4, 0x28, 0xc3,        // add rsp, 28h; ret
        0xcc, 0xcc, 0xcc,
        0, 0, 0, 0, 0, 0, 0, 0,              // 28: GetMonitorInfoW
        0xcc, 0xcc,
        0x48, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0xc3,  // 38: mov rax, target; ret
    };
    auto page = static_cast<BYTE*>(VirtualAlloc(nullptr, sizeof(code), MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE));
    require(page != nullptr, "no page for the engine's call");
    std::memcpy(page, code, sizeof(code));
    const auto import = &GetMonitorInfoW; const auto pointer = &target[0];
    std::memcpy(page + 28, &import, 8); std::memcpy(page + 40, &pointer, 8);
    if (!asEngine) page[19] = 1;
    MONITORINFO info{sizeof(info)};
    reinterpret_cast<BOOL(WINAPI*)(HMONITOR, LPMONITORINFO)>(page)(monitor, &info);
    VirtualFree(page, 0, MEM_RELEASE);
    return info.rcWork;
}
// What the engine renders, what its settings name and what it was told to use.
SIZE enginePicture{}, engineChosen{}, engineTold{};
int timesTold = 0;
void scaling(HINSTANCE instance, const std::filesystem::path& saved) {
    WNDCLASSW klass{}; klass.lpfnWndProc = engineWindow; klass.lpszClassName = L"QAQRWindowScaleTest"; klass.hInstance = instance;
    require(RegisterClassW(&klass) != 0, "engine fixture registration failed");
    const auto create = [&] {
        // Transparent and off the desktop, but shown: only such a window can be minimized.
        const auto window = CreateWindowExW(WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, klass.lpszClassName, L"QAQR scaling fixture",
            WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX, -20000, -20000, 800, 500, nullptr, nullptr, instance, nullptr);
        require(window != nullptr, "engine fixture creation failed");
        SetLayeredWindowAttributes(window, 0, 0, LWA_ALPHA);
        ShowWindow(window, SW_SHOWNOACTIVATE);
        return window;
    };
    // The window code keeps what every edge does with the picture to itself.
    auto window = create();
    require(ark::attachWindowResize(window), "could not attach to the engine fixture");
    require(ark::scaleModuleWindow(GetModuleHandleW(nullptr)), "could not redirect the window measurements");
    for (const SIZE shape : {SIZE{960, 540}, SIZE{1000, 625}, SIZE{1024, 540}}) for (WPARAM edge = WMSZ_LEFT; edge <= WMSZ_BOTTOMRIGHT; ++edge) {
        setClient(window, shape.cx, shape.cy);
        require(is(realClient(window), shape.cx, shape.cy) && is(engineClient(window), shape.cx, shape.cy) && !ark::windowScaling().render.cx, "the engine's own size was not taken");
        const auto before = engine;
        for (const LONG change : {203, -90, 61}) {
            const auto earlier = realClient(window);
            drag(window, edge, change, change);
            const auto client = realClient(window);
            require(!is(client, earlier.cx, earlier.cy), "the edge did not move");
            require(is(engineClient(window), shape.cx, shape.cy), "dragging changed the resolution");
            require(shape.cx == 1024 ? std::abs(client.cx * 540 - client.cy * 1024) <= 1024 : client.cx * shape.cy == client.cy * shape.cx, "the window lost the shape of the picture");
        }
        require(engine.sizes == before.sizes && engine.sizings == before.sizings && engine.dragEnds == before.dragEnds + 3, "the engine heard of the new size");
        // Back to its own size, or the next edge would start with the remembered one.
        drag(window, WMSZ_RIGHT, shape.cx - realClient(window).cx, 0);
        require(is(realClient(window), shape.cx, shape.cy) && !ark::windowScaling().render.cx, "the window did not find back to its own size");
    }

    setClient(window, 960, 540);
    drag(window, WMSZ_BOTTOMRIGHT, 480, 270);
    require(is(realClient(window), 1440, 810), "unexpected scaled size");
    // Every pixel of the picture is reached, and the way to the screen and back keeps it.
    POINT origin{}; ClientToScreen(window, &origin);
    for (const LONG at : {0L, 1L, 2L, 700L, 1439L}) {
        SendMessageW(window, WM_LBUTTONDOWN, 0, MAKELPARAM(at, at * 809 / 1439));
        require(engine.click.x == at * 960 / 1440 && engine.click.y == at * 809 / 1439 * 540 / 810, "a click landed elsewhere in the picture");
        POINT back = engine.clickOnScreen; ScreenToClient(window, &back);
        require(back.x == engine.click.x && back.y == engine.click.y, "the pointer moved on its way through the screen");
        require(std::abs(engine.clickOnScreen.x - origin.x - at) <= 1, "the picture's pixel lies elsewhere on the screen");
    }
    SendMessageW(window, WM_LBUTTONDOWN, 0, MAKELPARAM(-3, -3));
    require(engine.click.x == -2 && engine.click.y == -2, "a point outside of the window was lost");

    // Back from the taskbar the engine hears of its window, at its own resolution.
    ShowWindow(window, SW_SHOWMINNOACTIVE);
    require(IsIconic(window), "fixture was not minimized");
    engine.size = {};
    ShowWindow(window, SW_SHOWNOACTIVATE);
    require(is(engine.size, 960, 540) && is(realClient(window), 1440, 810), "restoring changed the resolution or the window");

    // Another program and another screen's density scale the window as well.
    const auto frame = [&] { RECT outer{}; GetWindowRect(window, &outer); const auto client = realClient(window); return SIZE{outer.right - outer.left - client.cx, outer.bottom - outer.top - client.cy}; }();
    MoveWindow(window, -20000, -20000, 1200 + frame.cx, 900 + frame.cy, TRUE);
    require(is(realClient(window), 1200, 675) && is(engineClient(window), 960, 540), "a size from outside changed the resolution or the shape");
    RECT suggested{-20000, -20000, -20000 + 1900 + frame.cx, -20000 + 1070 + frame.cy};
    SendMessageW(window, WM_DPICHANGED, MAKEWPARAM(192, 192), reinterpret_cast<LPARAM>(&suggested));
    require(is(realClient(window), 1904, 1071) && is(engineClient(window), 960, 540), "another density changed the resolution");

    // A picture as large as the screen: every edge still answers, and the end of a drag does not undo it.
    engine.fills = true;
    RECT outer{}; GetWindowRect(window, &outer);
    const auto hit = [&](LONG x, LONG y) { return SendMessageW(window, WM_NCHITTEST, 0, MAKELPARAM(x, y)); };
    const LONG middleX = (outer.left + outer.right) / 2, middleY = (outer.top + outer.bottom) / 2, dpi = static_cast<LONG>(GetDpiForWindow(window));
    const LONG side = frame.cx / 2 + MulDiv(3, dpi, 96), title = MulDiv(6, dpi, 96), corner = MulDiv(15, dpi, 96);
    require(hit(outer.left + side, middleY) == HTLEFT && hit(outer.right - 1 - side, middleY) == HTRIGHT && hit(middleX, outer.top + title) == HTTOP && hit(middleX, outer.bottom - 1 - side) == HTBOTTOM, "an edge cannot be hit");
    require(hit(outer.left + corner, outer.top + title) == HTTOPLEFT && hit(outer.left + side, outer.top + corner) == HTTOPLEFT && hit(outer.right - 1 - side, outer.top + corner) == HTTOPRIGHT, "a corner of the title bar cannot be hit");
    require(hit(outer.left + corner, outer.bottom - 1 - side) == HTBOTTOMLEFT && hit(outer.right - 1 - corner, outer.bottom - 1 - side) == HTBOTTOMRIGHT, "a bottom corner cannot be hit");
    engine.fills = false;
    require(hit(middleX, middleY) == HTCLIENT && hit(middleX, outer.top + MulDiv(16, dpi, 96)) == HTCAPTION, "the picture or the title bar was taken for an edge");
    engine.fills = true;
    drag(window, WMSZ_TOPLEFT, -400, -225);
    require(realClient(window).cx < 1904 && is(engineClient(window), 960, 540), "the engine took the smaller window back");
    engine.fills = false;

    // The size stays for the next start, until the window is dragged back.
    const auto kept = realClient(window);
    LONG written[6]{};
    { std::ifstream stream(saved); for (auto& value : written) stream >> value; }
    require(written[0] == 960 && written[1] == 540 && written[2] == kept.cx && written[3] == kept.cy, "the scaled size was not kept");
    // A resolution chosen in the game is the engine's again, also at the window's present size.
    GetWindowRect(window, &outer);
    SetWindowPos(window, nullptr, 0, 0, outer.right - outer.left, outer.bottom - outer.top, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE);
    require(is(engineClient(window), kept.cx, kept.cy) && !ark::windowScaling().render.cx, "a chosen resolution was scaled");
    const auto settle = [&](LONG width) {
        const auto deadline = GetTickCount64() + 5000;
        while (realClient(window).cx != width && GetTickCount64() < deadline) {
            MSG message{};
            while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) { TranslateMessage(&message); DispatchMessageW(&message); }
            Sleep(10);
        }
        return realClient(window).cx == width;
    };
    setClient(window, 960, 540);
    require(settle(kept.cx) && is(realClient(window), kept.cx, kept.cy) && is(engineClient(window), 960, 540), "the kept size was not applied");
    drag(window, WMSZ_RIGHT, 960 - kept.cx, 0);
    require(is(realClient(window), 960, 540) && !ark::windowScaling().render.cx && !std::filesystem::exists(saved), "the window's own size stayed scaled");
    // Fullscreen is the engine's too.
    drag(window, WMSZ_RIGHT, 160, 0);
    SetWindowLongPtrW(window, GWL_STYLE, WS_POPUP | WS_VISIBLE);
    SetWindowPos(window, nullptr, -20000, -20000, 1600, 900, SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
    require(is(engineClient(window), 1600, 900) && !ark::windowScaling().render.cx, "fullscreen was scaled");

    // The screen's own resolution does not fit into a window: it is rendered in
    // full and shown as large as there is room, with every edge in reach.
    MONITORINFO monitor{sizeof(monitor)};
    const auto screen = MonitorFromWindow(window, MONITOR_DEFAULTTOPRIMARY);
    GetMonitorInfoW(screen, &monitor);
    const auto& work = monitor.rcWork;
    const LONG width = monitor.rcMonitor.right - monitor.rcMonitor.left, height = monitor.rcMonitor.bottom - monitor.rcMonitor.top;
    const auto wide = room(screen, true), narrow = room(screen, false);
    require(wide.right - wide.left > width && wide.bottom - wide.top > height + 100 && std::abs(wide.left + wide.right - work.left - work.right) <= 1, "the engine would cut the resolution down");
    require(EqualRect(&narrow, &work), "another question about the screen was answered differently");
    SetWindowLongPtrW(window, GWL_STYLE, WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_VISIBLE);
    for (bool again : {false, true}) {
        setClient(window, width, height);
        GetWindowRect(window, &outer);
        const auto shown = realClient(window);
        require(is(engineClient(window), width, height) && is(ark::windowScaling().render, width, height), "the screen's resolution was not kept");
        require(outer.left >= work.left && outer.top >= work.top && outer.right <= work.right && outer.bottom <= work.bottom, "an edge lies outside of the work area");
        require(shown.cx * height == shown.cy * width && shown.cy > (work.bottom - work.top) * 3 / 4, "the picture was not fitted into the screen");
        if (again) break;
        drag(window, WMSZ_TOPRIGHT, -300, -300);
        require(realClient(window).cx < shown.cx && is(engineClient(window), width, height), "the large picture could not be made smaller");
        std::filesystem::remove(saved);
        setClient(window, 960, 540);
        require(is(realClient(window), 960, 540) && is(engineClient(window), 960, 540), "a smaller resolution stayed scaled");
        drag(window, WMSZ_RIGHT, 160, 0);  // another resolution is the remembered one now
    }
    DestroyWindow(window);

    // The engine's first question about its new window hands it over, without the watcher.
    klass.lpszClassName = L"UnityWndClass";
    window = CreateWindowExW(WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, klass.lpszClassName, L"QAQR engine fixture",
        WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU, -20000, -20000, 800, 500, nullptr, nullptr, instance, nullptr);
    require(!(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME), "the engine's window was taken too early");
    engineClient(window);
    require(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME, "the engine's window was not taken at once");
    // It starts with the resolution another start cut down: the settings know the whole one.
    const auto pump = [](DWORD time) {
        const auto deadline = GetTickCount64() + time;
        while (GetTickCount64() < deadline) {
            MSG message{};
            while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) { TranslateMessage(&message); DispatchMessageW(&message); }
            Sleep(10);
        }
    };
    enginePicture = {3838, 2044}; engineChosen = {3840, 2160};
    ark::setEngineScreen({[] { return enginePicture; }, [] { return engineChosen; }, [](SIZE size) { engineTold = size; ++timesTold; }});
    pump(2300);
    require(timesTold == 1 && is(engineTold, 3840, 2160), "the engine was not told once to use the chosen resolution");
    ark::setEngineScreen({});
    const std::string settings = R"({"seFlag":1,"resolutionSetting":{"width":3840,"height":2160,"isFullScreen":0,"isBorderless":0},"width":5})";
    const auto with = [&](std::string from, const char* to) { auto text = settings; text.replace(text.find(from), from.size(), to); return ark::chosenResolution(text); };
    require(is(ark::chosenResolution(settings), 3840, 2160), "the chosen resolution was not read");
    require(!with("isFullScreen\":0", "isFullScreen\":1").cx && !with("isBorderless\":0", "isBorderless\":1").cx, "fullscreen was read as a window's resolution");
    require(!with("resolutionSetting", "other").cx && !with("\"height\":2160", "\"tall\":2160").cx && !with("3840", "0").cx && !ark::chosenResolution("{").cx, "an unknown setting was read as a resolution");
    DestroyWindow(window);
}
// Runs the test again on a desktop of its own: its windows never appear in front of whoever uses the computer.
int onOwnDesktop() {
    wchar_t self[32768]{}; GetModuleFileNameW(nullptr, self, 32768);
    wchar_t name[] = L"arknights-window-fixtures", command[] = L"WindowTests --here";
    const auto desktop = CreateDesktopW(name, nullptr, nullptr, 0, GENERIC_ALL, nullptr);
    if (!desktop) { std::cerr << "no desktop for the test\n"; return 1; }
    STARTUPINFOW startup{sizeof(startup)}; startup.lpDesktop = name; startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE); startup.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    for (const auto handle : {startup.hStdOutput, startup.hStdError}) SetHandleInformation(handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT);
    PROCESS_INFORMATION process{};
    DWORD exit = 1;
    if (CreateProcessW(self, command, nullptr, nullptr, TRUE, 0, nullptr, nullptr, &startup, &process)) {
        if (WaitForSingleObject(process.hProcess, 25000) != WAIT_OBJECT_0) TerminateProcess(process.hProcess, 1);
        GetExitCodeProcess(process.hProcess, &exit);
        CloseHandle(process.hThread); CloseHandle(process.hProcess);
    }
    CloseDesktop(desktop);
    return static_cast<int>(exit);
}
int main(int argc, char**) {
    if (argc == 1) return onOwnDesktop();
    try {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        WNDCLASSW klass{}; klass.lpfnWndProc = fixedWindow; klass.lpszClassName = L"QAQRWindowResizeTest"; klass.hInstance = GetModuleHandleW(nullptr);
        require(RegisterClassW(&klass) != 0, "class registration failed");
        auto window = CreateWindowExW(0, klass.lpszClassName, L"QAQR isolated resize fixture", WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX, 100, 100, 800, 500, nullptr, nullptr, klass.hInstance, nullptr);
        require(window != nullptr, "window creation failed");
        setClient(window, 960, 540);
        RECT before{}; GetClientRect(window, &before);
        require(!(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME), "fixture was already resizable");
        require(ark::attachWindowResize(window), "could not attach resize handler");
        RECT client{}; GetClientRect(window, &client);
        require(client.right == before.right && client.bottom == before.bottom, "adding border changed the render area");
        require(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME, "resize border missing");
        for (const SIZE size : {SIZE{960, 540}, SIZE{1000, 625}, SIZE{900, 600}}) {
            setClient(window, size.cx, size.cy);
            GetClientRect(window, &client);
            const double ratio = static_cast<double>(client.right) / client.bottom;
            RECT original{}; GetWindowRect(window, &original);
            const LONG frameX = original.right - original.left - client.right, frameY = original.bottom - original.top - client.bottom;
            SendMessageW(window, WM_ENTERSIZEMOVE, 0, 0);
            MINMAXINFO limits{}; SendMessageW(window, WM_GETMINMAXINFO, 0, reinterpret_cast<LPARAM>(&limits));
            require(limits.ptMinTrackSize.x < 960 && limits.ptMaxTrackSize.x > 1280, "fixed resolution limits survived");
            for (WPARAM edge = WMSZ_LEFT; edge <= WMSZ_BOTTOMRIGHT; ++edge) for (bool shrink : {false, true}) {
                RECT rect = original;
                const LONG dx = shrink ? -150 : 203, dy = shrink ? -100 : 117;
                if (edge == WMSZ_LEFT || edge == WMSZ_TOPLEFT || edge == WMSZ_BOTTOMLEFT) rect.left -= dx;
                else if (edge != WMSZ_TOP && edge != WMSZ_BOTTOM) rect.right += dx;
                if (edge == WMSZ_TOP || edge == WMSZ_TOPLEFT || edge == WMSZ_TOPRIGHT) rect.top -= dy;
                else if (edge != WMSZ_LEFT && edge != WMSZ_RIGHT) rect.bottom += dy;
                require(SendMessageW(window, WM_SIZING, edge, reinterpret_cast<LPARAM>(&rect)) == TRUE, "resize message not handled");
                require(std::abs((rect.right - rect.left - frameX) - (rect.bottom - rect.top - frameY) * ratio) <= 1.1, "client aspect ratio changed");
                if (edge == WMSZ_LEFT || edge == WMSZ_TOPLEFT || edge == WMSZ_BOTTOMLEFT) require(rect.right == original.right, "opposite right edge moved");
                else require(rect.left == original.left, "opposite left edge moved");
                if (edge == WMSZ_TOP || edge == WMSZ_TOPLEFT || edge == WMSZ_TOPRIGHT) require(rect.bottom == original.bottom, "opposite bottom edge moved");
                else require(rect.top == original.top, "opposite top edge moved");
                require(rect.right - rect.left != original.right - original.left, "game's fixed sizing handler won");
            }
            SendMessageW(window, WM_EXITSIZEMOVE, 0, 0);
        }
        SetWindowLongPtrW(window, GWL_STYLE, WS_POPUP);
        require(!(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME), "fullscreen acquired a resize border");
        MINMAXINFO fullscreen{}; SendMessageW(window, WM_GETMINMAXINFO, 0, reinterpret_cast<LPARAM>(&fullscreen));
        require(fullscreen.ptMinTrackSize.x == 1280 && fullscreen.ptMaxTrackSize.x == 1280, "fullscreen limits were changed");
        SetWindowLongPtrW(window, GWL_STYLE, WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU);
        require(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME, "windowed mode did not restore border");
        DestroyWindow(window);
        // Exercise the actual worker -> window-thread hook handoff as well.
        // Fully transparent tool windows keep this fixture off the desktop.
        klass.lpszClassName = L"UnityWndClass";
        require(RegisterClassW(&klass) != 0, "Unity fixture registration failed");
        const auto saved = std::filesystem::temp_directory_path() / (L"qaqr-game-window-" + std::to_wstring(GetCurrentProcessId()) + L".txt");
        require(ark::startWindowResize(saved), "window watcher did not start");
        for (int iteration = 0; iteration < 2; ++iteration) {
            window = CreateWindowExW(WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, klass.lpszClassName, L"QAQR transparent fixture", WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU, -20000, -20000, 960, 540, nullptr, nullptr, klass.hInstance, nullptr);
            require(window != nullptr, "watcher fixture creation failed");
            SetLayeredWindowAttributes(window, 0, 0, LWA_ALPHA);
            ShowWindow(window, SW_SHOWNOACTIVATE);
            const auto deadline = GetTickCount64() + 5000;
            while (!(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME) && GetTickCount64() < deadline) {
                MSG message{};
                while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) { TranslateMessage(&message); DispatchMessageW(&message); }
                Sleep(10);
            }
            require(GetWindowLongPtrW(window, GWL_STYLE) & WS_THICKFRAME, "watcher failed to attach on the owning thread or recreate the hook");
            DestroyWindow(window);
        }
        scaling(klass.hInstance, saved);
        ark::stopWindowResize();
        std::cout << "Window resize: native HWND, eight edges, growth/shrink, 16:9/16:10/3:2, client area, anchors, fullscreen, thread handoff and window recreation passed\n"
            "Window scaling: fixed resolution on every edge, exact shapes, pointer, minimize, outside sizes, density, edges of a full screen, kept size and chosen resolutions passed\n";
        return 0;
    } catch (const std::exception& error) { std::cerr << error.what() << '\n'; return 1; }
}
