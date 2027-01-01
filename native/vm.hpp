#pragma once
#include <windows.h>
#include <atomic>
#include <cstdint>
#include <memory>
#include <stdexcept>
#include <string>

// The game's side of the runtime: exported IL2CPP functions and Unity's own calls behind its scripting
// API, looked up by name. Classes, objects, methods, fields and types stay opaque pointers. What another
// build of the game may lack is left empty, and the feature that needs it stays off.
namespace ark {
struct Vm {
    void* (*domainGet)() = nullptr;
    void* (*threadCurrent)() = nullptr;
    void* (*threadAttach)(void* domain) = nullptr;
    void (*threadDetach)(void* thread) = nullptr;
    void* (*invoke)(const void* method, void* object, void** arguments, void** exception) = nullptr;
    void* (*resolve)(const char* call) = nullptr;
    const wchar_t* (*stringChars)(void*) = nullptr;
    int32_t (*stringLength)(void*) = nullptr;
    void* (*stringNew)(const wchar_t*, int32_t) = nullptr;
    uint32_t (*handleNew)(void*, bool) = nullptr, (*handleWeak)(void*, bool) = nullptr;
    void* (*handleTarget)(uint32_t) = nullptr;
    void (*handleFree)(uint32_t) = nullptr;
    const void** (*assemblies)(void* domain, size_t* count) = nullptr;
    void* (*image)(const void* assembly) = nullptr;
    void* (*classFromName)(void* image, const char* space, const char* name) = nullptr;
    const void* (*methodFromName)(void* type, const char* name, int arguments) = nullptr;
    void* (*fieldFromName)(void* type, const char* name) = nullptr;
    size_t (*fieldOffset)(void* field) = nullptr;
    // The rest reads objects without knowing their classes in advance.
    const char* (*methodName)(const void* method) = nullptr;
    void* (*objectClass)(void* object) = nullptr;
    const char *(*className)(void*) = nullptr, *(*classSpace)(void*) = nullptr;
    void* (*classParent)(void*) = nullptr;
    int (*classRank)(void*) = nullptr;
    void* (*classFields)(void* type, void** iterator) = nullptr;
    bool (*isValueType)(void*) = nullptr;
    void* (*elementClass)(void* array) = nullptr;
    const void* (*classType)(void*) = nullptr;
    int (*fieldFlags)(void* field) = nullptr;
    const void* (*fieldType)(void* field) = nullptr;
    int (*typeKind)(const void* type) = nullptr;
    void* (*typeClass)(const void* type) = nullptr;
    void* (*typeObject)(const void* type) = nullptr;
    uint32_t (*arrayLength)(void* array) = nullptr;
    int32_t (*elementSize)(void* arrayClass) = nullptr;
    uint32_t (*arrayHeader)() = nullptr, (*objectHeader)() = nullptr;
};
struct Engine {
    using LoadBundle = void* (*)(void* path, uint32_t crc, uint64_t offset);
    using LoadAsset = void* (*)(void* bundle, void* name, void* type);
    // Calls the runtime stands in front of: these are the ones behind it.
    LoadBundle loadBundle = nullptr, loadBundleAsync = nullptr;
    void* (*finishedBundle)(void* request) = nullptr;
    void (*unload)(void* bundle, bool destroyObjects) = nullptr;
    LoadAsset loadAsset = nullptr, loadAssetAsync = nullptr, loadSubAssets = nullptr, loadSubAssetsAsync = nullptr;

    bool (*contains)(void* bundle, void* name) = nullptr;
    bool (*isDone)(void* operation) = nullptr;
    void* (*requestedAsset)(void* request) = nullptr;
    bool (*isLoading)() = nullptr;  // anything is loaded or queued: scenes, assets, the search for unused ones
    bool (*isMainThread)() = nullptr;
    int (*frameCount)() = nullptr;
    int (*targetFrameRate)() = nullptr;
    void (*setTargetFrameRate)(int) = nullptr;
    int (*vSyncCount)() = nullptr;
    void (*setVSyncCount)(int) = nullptr;
    uint64_t (*textureMemory)() = nullptr;
    int64_t (*allocatedMemory)() = nullptr;
    int (*screenWidth)() = nullptr, (*screenHeight)() = nullptr;
    void (*setResolution)(int width, int height, int mode, int rate) = nullptr;

    void* (*name)(void* object) = nullptr;
    void* (*components)(void* gameObject, void* type, bool typedArray, bool recursive, bool inactive, bool reverse, void* list) = nullptr;
    void* (*gameObject)(void* component) = nullptr;
    void* (*sharedMaterials)(void* renderer) = nullptr;
    void* (*rendererSprite)(void* renderer) = nullptr;
    void (*setRendererSprite)(void* renderer, void* sprite) = nullptr;
    void* (*spriteTexture)(void* sprite) = nullptr;
    // What of its texture a sprite shows, and where.
    void* (*spriteVertices)(void* sprite) = nullptr, *(*spriteCoordinates)(void* sprite) = nullptr;
    void (*spriteEdges)(void* sprite, float (&edges)[4]) = nullptr, (*spritePadding)(void* sprite, float (&padding)[4]) = nullptr;
    void* (*textureProperties)(void* material) = nullptr;
    void* (*materialTexture)(void* material, int property) = nullptr;
    void (*setMaterialTexture)(void* material, int property, void* texture) = nullptr;
    int (*textureWidth)(void*) = nullptr, (*textureHeight)(void*) = nullptr, (*textureFormat)(void*) = nullptr, (*mipCount)(void*) = nullptr;
    void (*copyTexture)(void* from, void* to) = nullptr;
    void* (*textData)(void* text) = nullptr;
    int64_t (*textSize)(void* text) = nullptr;
    void* (*allObjects)(void* type) = nullptr;
};
extern Vm vm;
extern Engine engine;
extern void* runtimeDomain;
extern std::atomic_bool detaching;  // the game ends: nothing may enter the VM any more

// Native-only lookups, possible before IL2CPP has started. Throws when one the runtime needs is missing.
void bindStartup(HMODULE gameAssembly);
void bindVm(HMODULE gameAssembly);
void bindEngine();
void* findClass(const char* space, const char* name);

// Where a UnityEngine.Object keeps the native object behind it.
extern size_t nativeOffset;
inline void*& nativeOf(void* object) { return *reinterpret_cast<void**>(static_cast<char*>(object) + nativeOffset); }

// Native Unity workers can enter a call without being IL2CPP threads. Any allocation, GC handle or managed
// invocation needs a registered stack. Only threads attached by this scope are detached again.
struct RuntimeThread {
    RuntimeThread();
    ~RuntimeThread();
    RuntimeThread(const RuntimeThread&) = delete;
    RuntimeThread& operator=(const RuntimeThread&) = delete;
    explicit operator bool() const { return ready; }
private:
    void* owned = nullptr;
    bool ready = false;
};
struct Managed {
    explicit Managed(void* object, bool weak = false);
    ~Managed();
    Managed(const Managed&) = delete;
    Managed& operator=(const Managed&) = delete;
    void* get() const;
private:
    uint32_t handle = 0;
};
inline std::shared_ptr<Managed> strong(void* object) { return std::make_shared<Managed>(object); }
inline std::shared_ptr<Managed> weak(void* object) { return std::make_shared<Managed>(object, true); }
std::wstring text(void* string);
}
