#include "bundles.hpp"
#include "frames.hpp"
#include "input.hpp"
#include "reload-ipc.hpp"
#include "window.hpp"
#include <MinHook.h>
#include <algorithm>
#include <fstream>
#include <mutex>

#pragma comment(lib, "advapi32.lib")

#ifndef ARK_VERSION
#define ARK_VERSION local
#endif
#ifndef ARK_COMMIT
#define ARK_COMMIT unknown
#endif
#define ARK_TEXT(value) #value
#define ARK_STRING(value) ARK_TEXT(value)

namespace {
using namespace ark;
constexpr const char* version = ARK_STRING(ARK_VERSION);
constexpr const char* commit = ARK_STRING(ARK_COMMIT);

fs::path executable, manifestFile;
HMODULE gameAssembly = nullptr;
ULONGLONG processStart = 0;
std::atomic<ULONGLONG> activeAfter = 0;
std::mutex stateMutex;
std::string state = "starting", detail;
std::atomic_bool gameUpdated = false;
BackgroundRate backgroundRate;
bool systemCursor = false, liveSwap = true, screenRefresh = false;

// Memory in use as the engine counts it, asked for by the pipe and read in the next frame.
std::atomic_bool memoryWanted = false;
std::atomic_uint64_t textureBytes = 0, allocatedBytes = 0;
HANDLE memoryRead = nullptr;

std::string mouse() {
    const auto stats = mouseCoalescingStats();
    return Fields().add("active", stats.active).add("redirected", stats.redirected).add("records", stats.records).add("delivered", stats.delivered)
        .add("relayed", stats.relayed).add("deferredMoves", stats.deferred).object();
}
std::string window() {
    const auto view = windowScaling();
    const auto size = [](SIZE value) { return "[" + std::to_string(value.cx) + "," + std::to_string(value.cy) + "]"; };
    return Fields().add("scalable", view.available).raw("render", size(view.render)).raw("client", size(view.client)).object();
}
std::string describe() {
    Fields status;
    status.add("success", true).add("protocol", canSwap ? 2 : 1).add("pid", GetCurrentProcessId()).add("version", version).add("commit", commit);
    { std::lock_guard lock(stateMutex); status.add("state", state).add("detail", detail); }
    status.add("activeAfterMs", activeAfter.load()).add("manifest", manifestFile.wstring()).add("gameUpdated", gameUpdated.load());
    describeBundles(status);
    status.add("liveSwap", canSwap && liveSwap).add("screenRefresh", canSwap && liveSwap && screenRefresh).add("systemCursor", systemCursor).add("backgroundRateLowered", backgroundRate.active())
        .raw("memory", Fields().add("textures", textureBytes.load()).add("allocated", allocatedBytes.load()).object())
        .raw("mouseCoalescing", mouse()).raw("window", window());
    return status.object();
}
void setState(const std::string& name, const std::string& text) {
    { std::lock_guard lock(stateMutex); state = name; detail = text; }
    journal(name + ": " + text);
    writeStatus(describe());
}

bool inFront() {
    DWORD process = 0;
    GetWindowThreadProcessId(GetForegroundWindow(), &process);
    return process == GetCurrentProcessId();
}
// The runtime's work on the main thread, at the start of a frame's first script call.
void frame() {
    static int last = -1;
    static ULONGLONG nextLook = 0;
    if (engine.frameCount) { const int now = engine.frameCount(); if (now == last) return; last = now; }
    try {
        if (bundlesWaiting) advanceBundles();
        if (const auto now = GetTickCount64(); backgroundRate.enabled() && now >= nextLook) { nextLook = now + 250; backgroundRate.step(inFront()); }
        if (memoryWanted.exchange(false)) {
            if (engine.textureMemory) textureBytes = engine.textureMemory();
            if (engine.allocatedMemory) allocatedBytes = engine.allocatedMemory();
            SetEvent(memoryRead);
        }
    } catch (...) { journal("error: the work of a frame was given up"); }
}
// Whether a script called this way may load bundles. Others run while the engine loads or draws.
bool startsFrame(const void* method) {
    const char* name = vm.methodName ? vm.methodName(method) : nullptr;
    return name && (!strcmp(name, "Update") || !strcmp(name, "LateUpdate") || !strcmp(name, "FixedUpdate") || !strcmp(name, "InvokeMoveNext"));
}

struct BindingsNotReady : std::runtime_error { using std::runtime_error::runtime_error; };
std::atomic<int> initializationState = 0, initializationDepth = 0;
std::atomic<ULONGLONG> nextInitializationAttempt = 0;
int (*originalInit)(const char*) = nullptr;
int (*originalInitUtf16)(const wchar_t*) = nullptr;
void (*originalShutdown)() = nullptr;
void initializeManagedRuntime();
void (*managedInitializer)() = initializeManagedRuntime;

void enterManagedRuntime() {
    // domain_get may allocate its singleton. Never poll it from a native
    // bootstrap thread: wait for Unity's initialization or a registered VM call.
    if (initializationState.load() != 0 || detaching.load() || initializationDepth.load() != 0 || GetTickCount64() < nextInitializationAttempt.load() || !vm.threadCurrent || !vm.threadCurrent()) return;
    int expected = 0;
    if (!initializationState.compare_exchange_strong(expected, 1)) return;
    try {
        runtimeDomain = vm.domainGet();
        if (!runtimeDomain) { initializationState.store(0); return; }
        managedInitializer();
        initializationState.store(2);
    } catch (const BindingsNotReady& error) {
        // Soon: every bundle loaded until then is the game's own.
        if (!nextInitializationAttempt.exchange(GetTickCount64() + 10)) setState("waiting-bindings", error.what());
        initializationState.store(0);
    } catch (const std::exception& error) {
        initializationState.store(3);
        setState("unsupported", error.what());
    }
}
struct InitializingUnity {
    InitializingUnity() { ++initializationDepth; }
    ~InitializingUnity() { --initializationDepth; }
};
int initializeUtf8(const char* name) {
    int result;
    { InitializingUnity scope; result = originalInit(name); }
    if (result) enterManagedRuntime();
    return result;
}
int initializeUtf16(const wchar_t* name) {
    int result;
    { InitializingUnity scope; result = originalInitUtf16(name); }
    if (result) enterManagedRuntime();
    return result;
}
void* invokeManaged(const void* method, void* object, void** parameters, void** exception) {
    enterManagedRuntime();
    thread_local int depth = 0;
    struct Level { int& depth; explicit Level(int& value) : depth(value) { ++depth; } ~Level() { --depth; } } level(depth);
    if (depth == 1 && (bundlesWaiting.load(std::memory_order_relaxed) || memoryWanted.load(std::memory_order_relaxed) || backgroundRate.enabled()) &&
        initializationState.load() == 2 && !detaching.load() && engine.isMainThread && engine.isMainThread() && startsFrame(method)) frame();
    return vm.invoke(method, object, parameters, exception);
}
void shutdownRuntime() {
    // Unity tears its domain down before DLL_PROCESS_DETACH. Resource hooks
    // must stop entering the VM during that earlier shutdown phase.
    detaching.store(true);
    setState("ended", "The game ended");
    originalShutdown();
}

// The game replaces this list last when it has updated itself.
class UpdateWatch {
public:
    void start() { first = stamps(); }
    void look() { if (!gameUpdated && stamps() != first) { gameUpdated = true; journal("the game updated its resources; Mods for the new ones need a new build"); } }
private:
    static std::string stamps() {
        std::string found;
        for (const auto* folder : {L"PersistentData/Bundles", L"StreamingAssets/AB/Windows"}) {
            WIN32_FILE_ATTRIBUTE_DATA info{};
            GetFileAttributesExW((executable.parent_path() / L"Arknights_Data" / folder / L"hot_update_list.json").c_str(), GetFileExInfoStandard, &info);
            found += std::to_string(info.nFileSizeLow) + ":" + std::to_string(info.ftLastWriteTime.dwHighDateTime) + ":" + std::to_string(info.ftLastWriteTime.dwLowDateTime) + ";";
        }
        return found;
    }
    std::string first;
} updateWatch;

std::string answer(const std::wstring& request) {
    if (request.starts_with(L"?loaded")) return Fields().add("success", true).add("pid", GetCurrentProcessId()).add("now", unixTime()).raw("bundles", describeLoaded(request.ends_with(L" assets"))).object();
    if (request.empty()) {
        if (canSwap && initializationState.load() == 2 && !detaching.load()) { ResetEvent(memoryRead); memoryWanted = true; WaitForSingleObject(memoryRead, 200); }
        updateWatch.look();
        return describe();
    }
    if (detaching.load()) throw std::runtime_error("Unity is shutting down");
    if (!canSwap) throw std::runtime_error("This game build does not expose the required single-Mod reload interfaces");
    if (request == L"?launch") { restoreLaunch(); return describe(); }
    if (!within(request, manifestFile.parent_path() / L"reloads")) throw std::runtime_error("Reload patch must be inside the active runtime's reload directory");
    const auto patch = readManifest(request);
    if (!patch.partial || normalized(patch.game) != normalized(executable)) throw std::runtime_error("Reload patch does not belong to this game");
    // Files the loader verified for the launch, or that came with an earlier patch, are not read again.
    static auto verified = readStamps(manifestFile);
    auto stamps = verified;
    verifyFiles(patch, stamps);
    verified.merge(stamps);
    applyPatch(patch);
    return describe();
}
void serve() {
    // Managed operations register only for their own scope. Keeping this
    // server attached while waiting for a pipe makes IL2CPP shutdown wait for
    // a thread that will never detach.
    WinHandle pipe(CreateNamedPipeW(pipeName(GetCurrentProcessId()).c_str(), PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
        PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS, 1, 65536, 65536, 0, nullptr));
    if (pipe.value == INVALID_HANDLE_VALUE) throw std::runtime_error("Cannot create the local reload endpoint");
    std::string written;
    for (;;) {
        WinHandle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
        OVERLAPPED connect{}; connect.hEvent = event.value;
        if (!ConnectNamedPipe(pipe.value, &connect)) {
            const auto error = GetLastError();
            if (error == ERROR_IO_PENDING) while (WaitForSingleObject(event.value, 5000) != WAIT_OBJECT_0) {
                if (detaching.load()) continue;
                updateWatch.look();
                if (auto status = describe(); status != written) { writeStatus(status); written = std::move(status); }
            } else if (error != ERROR_PIPE_CONNECTED) { DisconnectNamedPipe(pipe.value); Sleep(100); continue; }
        }
        std::string result;
        try {
            std::vector<wchar_t> bytes(32768);
            const auto size = pipeRead(pipe.value, bytes.data(), static_cast<DWORD>(bytes.size() * sizeof(wchar_t)));
            if (size < 2 || size % 2 || bytes[size / 2 - 1] != 0) throw std::runtime_error("Invalid reload message");
            const std::wstring request(bytes.data(), size / 2 - 1);
            if (request.find(L'\0') != std::wstring::npos) throw std::runtime_error("Invalid reload path");
            result = answer(request);
        } catch (const std::exception& error) {
            result = Fields().add("success", false).add("error", error.what()).object();
            journal(std::string("refused: ") + error.what());
        }
        try { pipeWrite(pipe.value, result.data(), static_cast<DWORD>(result.size())); char received = 0; pipeRead(pipe.value, &received, 1); } catch (...) {}
        DisconnectNamedPipe(pipe.value);
    }
}
DWORD WINAPI reloadServer(void*) {
    try { serve(); }
    catch (const std::exception& error) { journal(std::string("the endpoint ended: ") + error.what()); }
    return 0;
}

SIZE renderSize() { return detaching.load() ? SIZE{} : SIZE{engine.screenWidth(), engine.screenHeight()}; }
void chooseResolution(SIZE size) {
    constexpr int windowedMode = 3;
    if (!detaching.load()) engine.setResolution(size.cx, size.cy, windowedMode, 0);
}
// Unity keeps PlayerPrefs under the two names in app.info.
SIZE settingsResolution() {
    std::ifstream info(executable.parent_path() / (executable.stem().wstring() + L"_Data") / L"app.info");
    std::string company, product;
    if (!std::getline(info, company) || !std::getline(info, product)) return {};
    const auto trimmed = [](std::string text) { while (!text.empty() && (text.back() == '\r' || text.back() == ' ')) text.pop_back(); return wide(text); };
    const auto key = L"Software\\" + trimmed(company) + L"\\" + trimmed(product);
    std::string settings(64 * 1024, '\0');
    DWORD size = static_cast<DWORD>(settings.size());
    if (RegGetValueW(HKEY_CURRENT_USER, key.c_str(), L"common_setting_h2012961537", RRF_RT_REG_BINARY, nullptr, settings.data(), &size) != ERROR_SUCCESS) return {};
    settings.resize(size);
    return chosenResolution(settings);
}

// One of Unity's calls the runtime stands in front of, with the method of UnityEngine.AssetBundle that
// makes it. A method the game was built without has no caller, so its call is left alone.
struct Hook { const char* call; const char* method; int arguments; void* replacement; void** original; bool needed; };
void installHooks() {
    Hook hooks[] = {
        {"UnityEngine.AssetBundle::LoadFromFile_Internal", "LoadFromFile_Internal", 3, reinterpret_cast<void*>(&loadBundle), reinterpret_cast<void**>(&engine.loadBundle), true},
        {"UnityEngine.AssetBundle::Unload", "Unload", 1, reinterpret_cast<void*>(&unloadBundle), reinterpret_cast<void**>(&engine.unload), true},
        {"UnityEngine.AssetBundle::LoadAsset_Internal", "LoadAsset_Internal", 2, reinterpret_cast<void*>(&loadAsset), reinterpret_cast<void**>(&engine.loadAsset), true},
        {"UnityEngine.AssetBundle::LoadAssetAsync_Internal", "LoadAssetAsync_Internal", 2, reinterpret_cast<void*>(&loadAssetAsync), reinterpret_cast<void**>(&engine.loadAssetAsync), false},
        {"UnityEngine.AssetBundle::LoadAssetWithSubAssets_Internal", "LoadAssetWithSubAssets_Internal", 2, reinterpret_cast<void*>(&loadSubAssets), reinterpret_cast<void**>(&engine.loadSubAssets), false},
        {"UnityEngine.AssetBundle::LoadAssetWithSubAssetsAsync_Internal", "LoadAssetWithSubAssetsAsync_Internal", 2, reinterpret_cast<void*>(&loadSubAssetsAsync), reinterpret_cast<void**>(&engine.loadSubAssetsAsync), false},
        {"UnityEngine.AssetBundle::LoadFromFileAsync_Internal", "LoadFromFileAsync_Internal", 3, reinterpret_cast<void*>(&loadBundleAsync), reinterpret_cast<void**>(&engine.loadBundleAsync), false},
        {"UnityEngine.AssetBundleCreateRequest::get_assetBundle", "LoadFromFileAsync_Internal", 3, reinterpret_cast<void*>(&finishedBundle), reinterpret_cast<void**>(&engine.finishedBundle), false},
    };
    if (!vm.resolve(hooks[0].call)) throw BindingsNotReady("Waiting for Unity to register its calls");
    bindEngine();
    const auto type = findClass("UnityEngine", "AssetBundle"), object = findClass("UnityEngine", "Object");
    if (const auto field = object && vm.fieldFromName && vm.fieldOffset ? vm.fieldFromName(object, "m_CachedPtr") : nullptr) nativeOffset = vm.fieldOffset(field);
    prepareTargets();
    std::string missing;
    std::vector<void*> used;
    bool complete = nativeOffset && engine.isMainThread && vm.methodName;
    for (auto& hook : hooks) {
        const auto address = vm.resolve(hook.call);
        *hook.original = address;
        if (type && !vm.methodFromName(type, hook.method, hook.arguments)) continue;
        if (address && std::find(used.begin(), used.end(), address) == used.end() && MH_CreateHook(address, hook.replacement, hook.original) == MH_OK) { used.push_back(address); continue; }
        *hook.original = address;
        missing += std::string(missing.empty() ? "" : ", ") + hook.method;
        if (&hook == hooks) throw std::runtime_error("Unity's call for loading a bundle cannot be observed; Mods are not applied");
        if (hook.needed) complete = false;
    }
    // A bundle closed in another way than Unload would leave the game's wrapper pointing to it.
    if (type && (vm.methodFromName(type, "UnloadAllAssetBundles", 1) || vm.methodFromName(type, "UnloadAsync", 1))) complete = false;
    canSwap = complete;
    for (const auto address : used) MH_QueueEnableHook(address);
    if (MH_ApplyQueued() != MH_OK) throw std::runtime_error("Resource hook activation failed");
    activeAfter = GetTickCount64() - processStart;
    setState("active", std::string(canSwap ? "Bundles are redirected and follow patches" : "Bundles are redirected; this game build does not allow patches") + (missing.empty() ? "" : "; not observed: " + missing));
}
void initializeManagedRuntime() {
    RuntimeThread attached;
    if (!attached) throw std::runtime_error("IL2CPP thread registration failed");
    bindVm(gameAssembly);
    installHooks();
    if (engine.screenWidth && engine.screenHeight) setEngineScreen({&renderSize, &settingsResolution, engine.setResolution ? &chooseResolution : nullptr});
    HANDLE server = CreateThread(nullptr, 0, reloadServer, nullptr, 0, nullptr);
    if (!server) throw std::runtime_error("Could not start the reload endpoint");
    CloseHandle(server);
}
std::wstring option(const wchar_t* name) {
    wchar_t value[16]{};
    const auto length = GetEnvironmentVariableW(name, value, 16);
    return length < 16 ? std::wstring(value, length) : std::wstring();
}
DWORD WINAPI initialize(void*) {
    try {
        wchar_t location[32768]{}; GetModuleFileNameW(nullptr, location, 32768); executable = location;
        if (_wcsicmp(executable.filename().c_str(), L"Arknights.exe")) return 0;
        auto length = GetEnvironmentVariableW(L"QAQR_ARKNIGHTS_MANIFEST", location, 32768);
        if (!length || length >= 32768) return 0;
        const auto folder = fs::path(location).parent_path().parent_path();
        // Before anything that takes time: the engine is about to create its window.
        if (option(L"QAQR_ARKNIGHTS_RESIZABLE_WINDOW") == L"1") {
            HMODULE module = nullptr;
            if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_PIN,
                reinterpret_cast<LPCWSTR>(&startWindowResize), &module)) startWindowResize(folder / L"game-window.txt");
        }
        // ArkLoader verified the files before it started the game. Looking at them again would
        // delay the hooks while Unity is already starting to load resources.
        auto manifest = readManifest(location);
        if (manifest.partial || normalized(manifest.game) != normalized(executable)) return 0;
        manifestFile = manifest.file;
        useManifest(std::move(manifest));
        openJournal(folder);
        journal(std::string("runtime ") + version + " (" + commit + ")");
        if (option(L"QAQR_ARKNIGHTS_COALESCE_MOUSE") == L"1") startMouseCoalescing();
        if (option(L"QAQR_ARKNIGHTS_SYSTEM_CURSOR") == L"1") { systemCursor = true; refuseCursor(true); }
        liveSwap = option(L"QAQR_ARKNIGHTS_LIVE_SWAP") != L"0";
        screenRefresh = option(L"QAQR_ARKNIGHTS_SCREEN_REFRESH") == L"1";
        setPatching(liveSwap, screenRefresh);
        if (const int limit = _wtoi(option(L"QAQR_ARKNIGHTS_BACKGROUND_FPS").c_str()); limit >= 5 && limit <= 120) backgroundRate.setLimit(limit);
        memoryRead = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        setState("waiting-module", "Waiting for GameAssembly; no managed APIs have been called");
        for (int attempt = 0; attempt < 6000 && !gameAssembly; ++attempt) { gameAssembly = GetModuleHandleW(L"GameAssembly.dll"); if (!gameAssembly) Sleep(10); }
        if (!gameAssembly) throw std::runtime_error("GameAssembly.dll did not load");
        // Resolving exports is native-only. All managed setup runs after init
        // returns, or at a later VM invocation if the DLL was injected late.
        bindStartup(gameAssembly);
        const auto call = GetProcAddress(gameAssembly, "il2cpp_runtime_invoke"), shutdown = GetProcAddress(gameAssembly, "il2cpp_shutdown");
        if (!call) throw std::runtime_error("Required IL2CPP export is missing: il2cpp_runtime_invoke");
        if (MH_Initialize() != MH_OK) throw std::runtime_error("Hook initialization failed");
        const auto observe = [](FARPROC address, void* replacement, void** original) {
            return address && MH_CreateHook(reinterpret_cast<void*>(address), replacement, original) == MH_OK && MH_QueueEnableHook(reinterpret_cast<void*>(address)) == MH_OK;
        };
        if (!observe(call, reinterpret_cast<void*>(&invokeManaged), reinterpret_cast<void**>(&vm.invoke))) throw std::runtime_error("Could not observe the managed runtime entry");
        if (shutdown && !observe(shutdown, reinterpret_cast<void*>(&shutdownRuntime), reinterpret_cast<void**>(&originalShutdown))) throw std::runtime_error("Could not observe managed runtime shutdown");
        const auto init = GetProcAddress(gameAssembly, "il2cpp_init"), initUtf16 = GetProcAddress(gameAssembly, "il2cpp_init_utf16");
        observe(init, reinterpret_cast<void*>(&initializeUtf8), reinterpret_cast<void**>(&originalInit));
        if (initUtf16 != init) observe(initUtf16, reinterpret_cast<void*>(&initializeUtf16), reinterpret_cast<void**>(&originalInitUtf16));
        updateWatch.start();
        setState("waiting-managed-init", "Waiting for Unity to initialize IL2CPP; domain_get has not been called");
        if (MH_ApplyQueued() != MH_OK) throw std::runtime_error("Runtime observer activation failed");
        // Thousands of files are asked for their times here, not on the game's main thread.
        prepareTargets();
    } catch (const std::exception& error) { setState("unsupported", error.what()); }
    return 0;
}
}
extern "C" __declspec(dllexport) const char* QAQR_RuntimeProtocol() { return "qaqr-arknights-bundles-2"; }
BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_DETACH) { ark::detaching.store(true); ark::stopWindowResize(); }
    if (reason == DLL_PROCESS_ATTACH) { processStart = GetTickCount64(); DisableThreadLibraryCalls(instance); HANDLE thread = CreateThread(nullptr, 0, initialize, nullptr, 0, nullptr); if (thread) CloseHandle(thread); }
    return TRUE;
}
