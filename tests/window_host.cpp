// Runs the built ArkRuntime.dll as ArkLoader does: injected into a program named
// Arknights.exe that is already starting. Everything happens on a desktop of
// its own. Usage: Arknights.exe <empty folder> <ArkRuntime.dll>
#include <windows.h>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>

#pragma comment(lib, "user32.lib")

extern "C" __declspec(dllimport) int UnityMain();
namespace fs = std::filesystem;
void require(bool value, const char* message) { if (!value) throw std::runtime_error(message); }
int wmain(int argc, wchar_t** argv) {
    if (argc == 1) return UnityMain();
    try {
        wchar_t self[32768]{}; GetModuleFileNameW(nullptr, self, 32768);
        const fs::path folder = fs::absolute(argv[1]), manifest = folder / L"PC-Bundles/manifest.tsv";
        const std::wstring runtime = fs::absolute(argv[2]).wstring();
        fs::create_directories(manifest.parent_path());
        std::ofstream(manifest, std::ios::binary) << "QAQR-ARKNIGHTS-BUNDLES\t1\nGAME\t" << reinterpret_cast<const char*>(fs::path(self).u8string().c_str()) << "\n";
        SetEnvironmentVariableW(L"QAQR_ARKNIGHTS_MANIFEST", manifest.c_str());
        SetEnvironmentVariableW(L"QAQR_ARKNIGHTS_RESIZABLE_WINDOW", L"1");
        SetEnvironmentVariableW(L"QAQR_ARKNIGHTS_COALESCE_MOUSE", L"1");
        wchar_t name[] = L"arknights-window-test";
        const auto desktop = CreateDesktopW(name, nullptr, nullptr, 0, GENERIC_ALL, nullptr);
        require(desktop != nullptr, "no desktop for the test");
        STARTUPINFOW startup{sizeof(startup)}; startup.lpDesktop = name; startup.dwFlags = STARTF_USESTDHANDLES;
        startup.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
        SetHandleInformation(startup.hStdOutput, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT);
        PROCESS_INFORMATION process{};
        require(CreateProcessW(self, nullptr, nullptr, nullptr, TRUE, 0, nullptr, nullptr, &startup, &process), "the stand-in did not start");
        Sleep(100);
        const auto size = (runtime.size() + 1) * sizeof(wchar_t);
        const auto memory = VirtualAllocEx(process.hProcess, nullptr, size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
        WriteProcessMemory(process.hProcess, memory, runtime.c_str(), size, nullptr);
        const auto load = reinterpret_cast<LPTHREAD_START_ROUTINE>(GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "LoadLibraryW"));
        const auto thread = CreateRemoteThread(process.hProcess, nullptr, 0, load, memory, 0, nullptr);
        DWORD exit = 0;
        const bool loaded = thread && WaitForSingleObject(thread, 5000) == WAIT_OBJECT_0 && GetExitCodeThread(thread, &exit) && exit;
        const bool ended = WaitForSingleObject(process.hProcess, 20000) == WAIT_OBJECT_0;
        if (!ended) TerminateProcess(process.hProcess, 1);
        GetExitCodeProcess(process.hProcess, &exit);
        CloseDesktop(desktop);
        std::cout << '\n';
        require(loaded, "the runtime did not load");
        require(ended && !exit, "the injected runtime failed on the stand-in's window");
        std::cout << "Window scaling: the built runtime took over an engine's window by injection, kept the screen's resolution and answered every edge\n";
        return 0;
    } catch (const std::exception& error) { std::cerr << error.what() << '\n'; return 1; }
}
