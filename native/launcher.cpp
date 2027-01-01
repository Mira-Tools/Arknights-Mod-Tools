#include "manifest.hpp"
#include "reload-ipc.hpp"
#include <tlhelp32.h>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>

namespace {
struct Handle {
    HANDLE value = nullptr;
    explicit Handle(HANDLE v) : value(v) {}
    ~Handle() { if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
};
bool gameRunning() {
    Handle snapshot(CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0));
    if (snapshot.value == INVALID_HANDLE_VALUE) throw std::runtime_error("Cannot enumerate processes");
    PROCESSENTRY32W entry{}; entry.dwSize = sizeof(entry);
    if (Process32FirstW(snapshot.value, &entry)) do { if (!_wcsicmp(entry.szExeFile, L"Arknights.exe")) return true; } while (Process32NextW(snapshot.value, &entry));
    return false;
}
DWORD gameProcess(const ark::fs::path& game) {
    Handle snapshot(CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0));
    if (snapshot.value == INVALID_HANDLE_VALUE) throw std::runtime_error("Cannot enumerate processes");
    DWORD found = 0;
    PROCESSENTRY32W entry{}; entry.dwSize = sizeof(entry);
    if (Process32FirstW(snapshot.value, &entry)) do {
        if (_wcsicmp(entry.szExeFile, L"Arknights.exe")) continue;
        Handle process(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, entry.th32ProcessID));
        wchar_t location[32768]{}; DWORD length = 32768;
        if (!process.value || !QueryFullProcessImageNameW(process.value, 0, location, &length) || ark::normalized(location) != ark::normalized(game)) continue;
        if (found) throw std::runtime_error("Multiple matching Arknights processes are running");
        found = entry.th32ProcessID;
    } while (Process32NextW(snapshot.value, &entry));
    if (!found) throw std::runtime_error("Start Arknights using QAQR before reloading a Mod");
    return found;
}
struct LaunchOptions {
    bool resizableWindow = false, coalesceMouse = false, systemCursor = false, screenRefresh = false;
    int backgroundFps = 0;
};
// QAQR_ARKNIGHTS_LIVE_SWAP=0 has no option: it is the way out for whoever starts the loader.
bool controlled(const std::wstring& name) { return !_wcsnicmp(name.c_str(), L"QAQR_ARKNIGHTS_", 15) && _wcsicmp(name.c_str(), L"QAQR_ARKNIGHTS_LIVE_SWAP"); }
std::vector<wchar_t> environment(const std::wstring& manifest, const LaunchOptions& options) {
    std::map<std::wstring, std::wstring> values;
    wchar_t* block = GetEnvironmentStringsW();
    if (!block) throw std::runtime_error("Cannot read process environment");
    for (const wchar_t* item = block; *item; item += wcslen(item) + 1) {
        std::wstring line(item); auto separator = line.find(L'=', line[0] == L'=' ? 1 : 0);
        if (separator != std::wstring::npos && !controlled(line.substr(0, separator))) values.emplace(line.substr(0, separator), line.substr(separator + 1));
    }
    FreeEnvironmentStringsW(block);
    values[L"QAQR_ARKNIGHTS_MANIFEST"] = manifest;
    values[L"QAQR_ARKNIGHTS_RESIZABLE_WINDOW"] = options.resizableWindow ? L"1" : L"0";
    values[L"QAQR_ARKNIGHTS_COALESCE_MOUSE"] = options.coalesceMouse ? L"1" : L"0";
    values[L"QAQR_ARKNIGHTS_SYSTEM_CURSOR"] = options.systemCursor ? L"1" : L"0";
    values[L"QAQR_ARKNIGHTS_SCREEN_REFRESH"] = options.screenRefresh ? L"1" : L"0";
    values[L"QAQR_ARKNIGHTS_BACKGROUND_FPS"] = std::to_wstring(options.backgroundFps);
    std::vector<wchar_t> output;
    for (const auto& [key, value] : values) { auto line = key + L"=" + value; output.insert(output.end(), line.begin(), line.end()); output.push_back(0); }
    output.push_back(0); return output;
}
LPTHREAD_START_ROUTINE remoteLoadLibrary(DWORD pid) {
    auto function = GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "LoadLibraryW");
    HMODULE owner = nullptr;
    if (!function || !GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT, reinterpret_cast<LPCWSTR>(function), &owner)) throw std::runtime_error("LoadLibraryW is unavailable");
    wchar_t file[32768]{}; GetModuleFileNameW(owner, file, 32768);
    auto name = ark::fs::path(file).filename().wstring();
    auto offset = reinterpret_cast<uintptr_t>(function) - reinterpret_cast<uintptr_t>(owner);
    for (int attempt = 0; attempt < 100; ++attempt) {
        Handle snapshot(CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid));
        if (snapshot.value != INVALID_HANDLE_VALUE) {
            MODULEENTRY32W entry{}; entry.dwSize = sizeof(entry);
            if (Module32FirstW(snapshot.value, &entry)) do {
                if (!_wcsicmp(entry.szModule, name.c_str())) return reinterpret_cast<LPTHREAD_START_ROUTINE>(entry.modBaseAddr + offset);
            } while (Module32NextW(snapshot.value, &entry));
        }
        Sleep(50);
    }
    throw std::runtime_error("Cannot resolve the new process loader; no fallback is attempted");
}
DWORD launch(const ark::Manifest& manifest, const ark::fs::path& runtime, const LaunchOptions& options) {
    Handle mutex(CreateMutexW(nullptr, TRUE, L"Local\\QAQR_Arknights_Source_Launch"));
    if (!mutex.value || GetLastError() == ERROR_ALREADY_EXISTS || gameRunning()) throw std::runtime_error("Close Arknights before changing or launching Mods");
    auto env = environment(manifest.file.wstring(), options);
    auto command = L"\"" + manifest.game.wstring() + L"\"";
    STARTUPINFOW startup{}; startup.cb = sizeof(startup); PROCESS_INFORMATION process{};
    if (!CreateProcessW(manifest.game.c_str(), command.data(), nullptr, nullptr, FALSE, CREATE_UNICODE_ENVIRONMENT, env.data(), manifest.game.parent_path().c_str(), &startup, &process)) throw std::runtime_error("Could not start the selected game");
    Handle game(process.hProcess), mainThread(process.hThread);
    const auto dll = runtime.wstring(); const auto size = (dll.size() + 1) * sizeof(wchar_t);
    void* memory = VirtualAllocEx(game.value, nullptr, size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!memory) throw std::runtime_error("The game started but runtime loading was denied");
    bool completed = true;
    try {
        SIZE_T written = 0;
        if (!WriteProcessMemory(game.value, memory, dll.c_str(), size, &written) || written != size) throw std::runtime_error("Runtime path transfer failed");
        auto loader = remoteLoadLibrary(process.dwProcessId);
        Handle thread(CreateRemoteThread(game.value, nullptr, 0, loader, memory, 0, nullptr));
        if (!thread.value) { completed = true; throw std::runtime_error("Runtime loading was denied; no protection bypass is implemented"); }
        completed = false;
        if (WaitForSingleObject(thread.value, 15000) != WAIT_OBJECT_0) throw std::runtime_error("Runtime loading timed out");
        completed = true; DWORD exit = 0;
        if (!GetExitCodeThread(thread.value, &exit) || !exit) throw std::runtime_error("Runtime library did not load");
    } catch (...) { if (completed) VirtualFreeEx(game.value, memory, 0, MEM_RELEASE); throw; }
    VirtualFreeEx(game.value, memory, 0, MEM_RELEASE);
    return process.dwProcessId;
}
// What the runtime wrote down itself, for a game that does not answer.
std::string lastState(const ark::Manifest& manifest, DWORD pid) {
    std::ifstream stream(manifest.file.parent_path().parent_path() / L"runtime-status.json", std::ios::binary);
    std::ostringstream text; text << stream.rdbuf();
    const auto status = text.str();
    return status.find("\"pid\":" + std::to_string(pid) + ",") == std::string::npos ? std::string() : status;
}
constexpr const char* usage = "Usage: ArkLoader --status | --check --manifest <manifest.tsv> [--changed-only] |"
    " --launch --manifest <manifest.tsv> [--resizable-window] [--coalesce-mouse] [--system-cursor] [--screen-refresh] [--background-fps <5-120>] |"
    " --reload|--launch-state|--runtime-status|--loaded --manifest <manifest.tsv> [--pid <pid>] [--assets]";
}
int wmain(int argc, wchar_t** argv) {
    bool checkingManifest = false;
    try {
        const std::vector<std::wstring> arguments(argv + 1, argv + argc);
        const auto command = arguments.empty() ? std::wstring() : arguments[0];
        if (arguments.size() == 1 && command == L"--status") { std::cout << "{\"success\":true,\"running\":" << (gameRunning() ? "true" : "false") << "}"; return 0; }
        const bool check = command == L"--check", start = command == L"--launch";
        const bool reload = command == L"--reload", loaded = command == L"--loaded", restore = command == L"--launch-state";
        const bool ask = reload || loaded || restore || command == L"--runtime-status";
        if ((!check && !start && !ask) || arguments.size() < 3 || arguments[1] != L"--manifest") throw std::runtime_error(usage);
        const ark::fs::path manifestFile(arguments[2]);
        LaunchOptions options;
        bool changedOnly = false, assets = false;
        std::wstring expected;
        std::set<std::wstring> given;
        for (size_t index = 3; index < arguments.size(); ++index) {
            const auto& flag = arguments[index];
            const auto value = [&] { if (++index == arguments.size()) throw std::runtime_error(usage); return arguments[index]; };
            if (!given.insert(flag).second) throw std::runtime_error(usage);
            if (check && flag == L"--changed-only") changedOnly = true;
            else if (start && flag == L"--resizable-window") options.resizableWindow = true;
            else if (start && flag == L"--coalesce-mouse") options.coalesceMouse = true;
            else if (start && flag == L"--system-cursor") options.systemCursor = true;
            else if (start && flag == L"--screen-refresh") options.screenRefresh = true;
            else if (start && flag == L"--background-fps") { options.backgroundFps = _wtoi(value().c_str()); if (options.backgroundFps < 5 || options.backgroundFps > 120) throw std::runtime_error(usage); }
            else if (ask && flag == L"--pid") expected = value();
            else if (loaded && flag == L"--assets") assets = true;
            else throw std::runtime_error(usage);
        }
        if (ask) {
            const auto manifest = ark::readManifest(manifestFile, true);
            if (reload && !manifest.partial) throw std::runtime_error("Live reload requires a scoped patch manifest");
            const auto pid = gameProcess(manifest.game);
            if (!expected.empty() && std::to_wstring(pid) != expected) throw std::runtime_error("The game restarted while the reload was being prepared; retry the Mod reload");
            try { std::cout << ark::runtimeRequest(pid, reload ? manifest.file.wstring() : restore ? L"?launch" : loaded ? assets ? L"?loaded assets" : L"?loaded" : L""); }
            catch (const std::exception& error) {
                const auto state = reload || restore ? std::string() : lastState(manifest, pid);
                std::cout << "{\"success\":false,\"code\":\"NO_RUNTIME\",\"error\":" << ark::jsonString(error.what()) << (state.empty() ? "" : ",\"runtime\":" + state) << "}";
                return 1;
            }
            return 0;
        }
        // Only this stage can ask the manager to rebuild and retry. Once we
        // reach launch(), even an error may mean the game is already running.
        checkingManifest = true;
        const auto manifest = ark::readManifest(manifestFile);
        const auto verified = ark::verifyManifest(manifest, check && !changedOnly);
        if (manifest.partial && start) throw std::runtime_error("Cannot launch from a partial reload patch");
        checkingManifest = false;
        wchar_t executable[32768]{}; GetModuleFileNameW(nullptr, executable, 32768);
        auto runtime = ark::fs::path(executable).parent_path() / L"ArkRuntime.dll";
        if (!ark::fs::is_regular_file(runtime) || ark::hasLink(runtime)) throw std::runtime_error("Built runtime DLL is missing");
        if (check) {
            std::cout << "{\"success\":true,\"protocol\":1,\"bundles\":" << manifest.entries.size()
                << ",\"verifiedFiles\":" << verified.files << ",\"verifiedBytes\":" << verified.bytes << ",\"gameStarted\":false}";
        } else {
            auto pid = launch(manifest, runtime, options);
            std::cout << "{\"success\":true,\"pid\":" << pid << ",\"runtimePending\":true"
                << ",\"verifiedFiles\":" << verified.files << ",\"verifiedBytes\":" << verified.bytes << "}";
        }
        return 0;
    } catch (const std::exception& error) {
        std::cout << "{\"success\":false,";
        if (checkingManifest) std::cout << "\"code\":\"INVALID_MANIFEST\",";
        std::cout << "\"error\":" << ark::jsonString(error.what()) << "}";
        return 1;
    }
}
