#pragma once
// A small stand-in for IL2CPP and Unity: classes with fields, objects with something native behind them, and
// bundles that hold one prefab. It keeps the rules the runtime depends on: two bundles with the same contents
// cannot be open at once, closing one clears the wrapper Unity made for it and no other, an unloaded wrapper
// reads nothing, objects on screen survive Unload(false), and only registered threads may touch the collector. It is no evidence of how the real game behaves.
#include "../native/vm.hpp"
#include <algorithm>
#include <cstddef>
#include <cstring>
#include <filesystem>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <vector>

namespace fake {
struct Class;
struct Field { std::string name; size_t offset; int kind; Class* type; int flags = 0; };
struct Class { std::string space, name; Class* parent = nullptr; std::vector<Field> fields; bool value = false; Class* element = nullptr; };
struct Native { std::wstring name; int width = 0, height = 0, format = 25, mips = 1, pixels = 0; std::string text; };
struct Object { Class* type; Native* native = nullptr; };
struct Array { Class* type; void* reserved; uint64_t length; void* items[64]; };
enum Kind { Integer = 8, Reference = 0x12, List = 0x1d };

inline Class object{"UnityEngine", "Object"}, component{"UnityEngine", "Component", &object}, behaviour{"UnityEngine", "MonoBehaviour", &component},
    scriptable{"UnityEngine", "ScriptableObject", &object}, renderer{"UnityEngine", "MeshRenderer", nullptr}, rendererBase{"UnityEngine", "Renderer", &component},
    gameObject{"UnityEngine", "GameObject", &object}, material{"UnityEngine", "Material", &object}, texture{"UnityEngine", "Texture2D", &object},
    sprite{"UnityEngine", "Sprite", &object}, textAsset{"UnityEngine", "TextAsset", &object}, bundle{"UnityEngine", "AssetBundle", &object},
    request{"UnityEngine", "AssetBundleRequest"}, image{"UnityEngine.UI", "Image", &behaviour}, model{"Spine.Unity", "SkeletonDataAsset", &scriptable},
    atlas{"Spine.Unity", "SpineAtlasAsset", &scriptable}, animation{"Spine.Unity", "SkeletonAnimation", &behaviour}, objects{"UnityEngine", "Object[]", nullptr, {}, false, &object};

struct Material : Object { Object* main = nullptr; };
struct Sprite : Object { Object* picture = nullptr; float outline = 0; };
struct Image : Object { Object* shown = nullptr; };
struct Renderer : Object { Material* material = nullptr; };
struct Model : Object { Array* atlases = nullptr; Object* skeleton = nullptr; };
struct Atlas : Object { Object* file = nullptr; Array* materials = nullptr; };
struct Animation : Object { Model* data = nullptr; };
struct Prefab : Object { std::vector<Object*> parts; Object *art = nullptr, *body = nullptr; Image* picture = nullptr; };
struct Request : Object { bool done = false; Object* result = nullptr; };

// What a bundle file holds.
struct Content { std::wstring identity; int art = 0, artSize = 512, body = 0; std::string skeleton = "bones"; float outline = 0; int depth = 0; bool cursor = false; };
struct NativeBundle : Native { Content content; Prefab* prefab = nullptr; bool open = true; Object* wrapper = nullptr; };

inline std::map<std::filesystem::path, Content> files;
inline std::set<std::wstring> opened;
inline std::vector<Image*> images;
inline std::vector<Request*> requests;
inline int openings = 0, copies = 0, rate = 120, sync = 1, frames = 0;
inline bool refuseStrings = false, loading = false;
inline int refusedCloses = 0;                   // so many times a bundle cannot be closed
inline void (*whileClosing)() = nullptr;        // scripts that run inside of Unload
inline void (*afterReading)() = nullptr;

inline thread_local bool registered = false;
inline std::atomic_int attached = 0, detached = 0, strangers = 0;
inline std::map<uint32_t, std::pair<void*, bool>> handles;
inline std::mutex handleMutex;
inline void requireThread() { if (!registered) { ++strangers; throw std::runtime_error("Collecting from unknown thread"); } }
// Drops what only weak handles refer to.
inline void collect(void* object) {
    std::lock_guard lock(handleMutex);
    for (const auto& [_, handle] : handles) if (handle.first == object && !handle.second) return;
    for (auto& [_, handle] : handles) if (handle.first == object) handle.first = nullptr;
}
inline Array* arrayOf(std::vector<Object*> items) {
    auto array = new Array{&objects, nullptr, items.size(), {}};
    std::copy(items.begin(), items.end(), array->items);
    return array;
}
template<class T> T* make(Class& type, std::wstring name = L"part") { auto made = new T; made->type = &type; made->native = new Native{std::move(name)}; return made; }
inline Prefab* build(const Content& content) {
    auto prefab = make<Prefab>(gameObject);
    auto picture = [](const wchar_t* name, int size, int pixels) { auto made = make<Object>(texture, name); made->native->width = made->native->height = size; made->native->pixels = pixels; return made; };
    prefab->art = picture(L"art", content.artSize, content.art);
    prefab->body = picture(L"body", 1024, content.body);
    auto drawn = make<Sprite>(sprite); drawn->picture = prefab->art; drawn->outline = content.outline;
    prefab->picture = make<Image>(image); prefab->picture->shown = drawn;
    images.push_back(prefab->picture);
    auto skin = make<Material>(material); skin->main = prefab->body;
    auto pages = make<Atlas>(atlas); pages->file = make<Object>(textAsset); pages->file->native->text = "page"; pages->materials = arrayOf({skin});
    auto data = make<Model>(model); data->atlases = arrayOf({pages}); data->skeleton = make<Object>(textAsset); data->skeleton->native->text = content.skeleton;
    auto mesh = make<Renderer>(renderer); mesh->material = skin;
    auto player = make<Animation>(animation); player->data = data;
    prefab->parts = {mesh, prefab->picture, player};
    Object* nested = nullptr;
    for (int i = 0; i < content.depth; ++i) nested = reinterpret_cast<Object*>(arrayOf({nested}));
    if (nested) prefab->parts.insert(prefab->parts.begin() + 1, nested);  // between a model's mesh and its data
    return prefab;
}
inline NativeBundle* behind(void* wrapper) { return static_cast<NativeBundle*>(static_cast<Object*>(wrapper)->native); }
inline void* load(void* path, uint32_t, uint64_t) {
    const auto found = files.find(std::filesystem::path(ark::normalized(*static_cast<std::wstring*>(path))));
    if (found == files.end() || !opened.insert(found->second.identity).second) return nullptr;
    ++openings;
    auto native = new NativeBundle; native->content = found->second;
    native->name = native->content.cursor ? L"init/mouse/pc_mouse_mgr.ab" : L"pages/a.ab";
    return native->wrapper = new Object{&bundle, native};
}
// What Unity does to an object nothing seems to use.
inline void destroy(Prefab* prefab) {
    for (auto* part : {prefab->art, prefab->body, static_cast<Object*>(prefab->picture), static_cast<Object*>(prefab)}) part->native = nullptr;
    for (auto* shown : images) if (shown == prefab->picture) shown->shown->native = nullptr;
}
inline void unload(void* wrapper, bool) {
    const auto native = behind(wrapper);
    if (!native) throw std::runtime_error("A released wrapper was released again");
    if (whileClosing) std::exchange(whileClosing, nullptr)();
    if (refusedCloses && refusedCloses--) return;
    if (native->open) { native->open = false; opened.erase(native->content.identity); }
    native->wrapper->native = nullptr;
}
inline void* read(void* wrapper, void* name, void*) {
    const auto native = behind(wrapper);
    if (!native || !native->open) throw std::runtime_error("A stale wrapper reached Unity");
    // The one with the cursor gives it by any name, as the game gets it once the bundle is open.
    if (!native->content.cursor && *static_cast<std::wstring*>(name) != L"dyn/prefab") return nullptr;
    if (!native->prefab) native->prefab = build(native->content);
    if (afterReading) afterReading();
    return native->prefab;
}
inline bool contains(void* wrapper, void* name) {
    const auto native = behind(wrapper);
    if (!native || !native->open) throw std::runtime_error("A stale wrapper reached Unity");
    const auto& wanted = *static_cast<std::wstring*>(name);
    return native->content.cursor ? wanted == L"dyn/mouse/pc_mouse_mgr.prefab" : wanted == L"dyn/prefab";
}
inline void* readLater(void* wrapper, void* name, void* type) {
    auto made = new Request; made->type = &request; made->result = static_cast<Object*>(read(wrapper, name, type));
    requests.push_back(made);
    return made;
}
inline void finishRequests() { for (auto* item : requests) item->done = true; requests.clear(); }
inline int setSprite, update, other;  // methods
inline void* invoke(const void* method, void* self, void** arguments, void**) {
    if (method == &setSprite) static_cast<Image*>(self)->shown = static_cast<Object*>(arguments[0]);
    return nullptr;
}

inline void install() {
    using namespace ark;
    rendererBase.fields = {}; renderer.parent = &rendererBase;
    image.fields = {{"m_Sprite", offsetof(Image, shown), Reference, &sprite}};
    model.fields = {{"atlasAssets", offsetof(Model, atlases), List, &objects}, {"skeletonJSON", offsetof(Model, skeleton), Reference, &textAsset}};
    atlas.fields = {{"atlasFile", offsetof(Atlas, file), Reference, &textAsset}, {"materials", offsetof(Atlas, materials), List, &objects}};
    animation.fields = {{"skeletonDataAsset", offsetof(Animation, data), Reference, &model}};
    nativeOffset = offsetof(Object, native);
    vm.threadCurrent = []() -> void* { return registered ? &object : nullptr; };
    vm.threadAttach = [](void*) -> void* { ++attached; registered = true; return &object; };
    vm.threadDetach = [](void*) { requireThread(); ++detached; registered = false; };
    vm.domainGet = []() -> void* { requireThread(); return &object; };
    vm.invoke = invoke;
    vm.stringChars = [](void* value) { requireThread(); return static_cast<std::wstring*>(value)->c_str(); };
    vm.stringLength = [](void* value) { requireThread(); return static_cast<int32_t>(static_cast<std::wstring*>(value)->size()); };
    vm.stringNew = [](const wchar_t* value, int32_t size) -> void* { requireThread(); if (refuseStrings) throw 1; return new std::wstring(value, size); };
    const auto keep = [](void* value, bool isWeak) { requireThread(); std::lock_guard lock(handleMutex); static uint32_t next = 1; handles[next] = {value, isWeak}; return next++; };
    static const auto retain = keep;
    vm.handleNew = [](void* value, bool) { return retain(value, false); };
    vm.handleWeak = [](void* value, bool) { return retain(value, true); };
    vm.handleTarget = [](uint32_t id) -> void* { requireThread(); std::lock_guard lock(handleMutex); const auto found = handles.find(id); return found == handles.end() ? nullptr : found->second.first; };
    vm.handleFree = [](uint32_t id) { requireThread(); std::lock_guard lock(handleMutex); handles.erase(id); };
    vm.assemblies = [](void*, size_t* count) -> const void** { static const void* one = &object; *count = 1; return &one; };
    vm.image = [](const void*) -> void* { return &object; };
    vm.classFromName = [](void*, const char* space, const char* name) -> void* {
        for (auto* type : {&object, &component, &rendererBase, &image}) if (type->space == space && type->name == name) return type;
        return nullptr;
    };
    vm.methodFromName = [](void*, const char* name, int) -> const void* { return std::string(name) == "set_sprite" ? &setSprite : nullptr; };
    vm.methodName = [](const void* method) { return method == &update ? "Update" : "OnDestroy"; };
    vm.fieldFromName = [](void* type, const char* name) -> void* {
        for (auto current = static_cast<Class*>(type); current; current = current->parent) for (auto& field : current->fields) if (field.name == name) return &field;
        return nullptr;
    };
    vm.fieldOffset = [](void* field) { return static_cast<Field*>(field)->offset; };
    vm.objectClass = [](void* value) -> void* { return static_cast<Object*>(value)->type; };
    vm.className = [](void* type) { return static_cast<Class*>(type)->name.c_str(); };
    vm.classSpace = [](void* type) { return static_cast<Class*>(type)->space.c_str(); };
    vm.classParent = [](void* type) -> void* { return static_cast<Class*>(type)->parent; };
    vm.classRank = [](void* type) { return static_cast<Class*>(type)->element ? 1 : 0; };
    vm.classFields = [](void* type, void** iterator) -> void* {
        auto& fields = static_cast<Class*>(type)->fields;
        auto& index = *reinterpret_cast<size_t*>(iterator);
        return index < fields.size() ? &fields[index++] : nullptr;
    };
    vm.isValueType = [](void* type) { return static_cast<Class*>(type)->value; };
    vm.elementClass = [](void* type) -> void* { return static_cast<Class*>(type)->element; };
    vm.classType = [](void* type) -> const void* { return type; };
    vm.fieldFlags = [](void* field) { return static_cast<Field*>(field)->flags; };
    vm.fieldType = [](void* field) -> const void* { return field; };
    vm.typeKind = [](const void* field) { return static_cast<const Field*>(field)->kind; };
    vm.typeClass = [](const void* field) -> void* { return static_cast<const Field*>(field)->type; };
    vm.typeObject = [](const void* type) { return const_cast<void*>(type); };
    vm.arrayLength = [](void* value) { return static_cast<uint32_t>(static_cast<Array*>(value)->length); };
    vm.elementSize = [](void*) { return 8; };
    vm.arrayHeader = [] { return static_cast<uint32_t>(offsetof(Array, items)); };
    vm.objectHeader = [] { return 16u; };

    engine.loadBundle = load; engine.unload = unload; engine.loadAsset = read; engine.loadAssetAsync = readLater; engine.contains = contains;
    engine.isDone = [](void* value) { return static_cast<Request*>(value)->done; };
    engine.requestedAsset = [](void* value) -> void* { return static_cast<Request*>(value)->result; };
    engine.isLoading = [] { return loading; };
    engine.isMainThread = [] { static const auto main = GetCurrentThreadId(); return GetCurrentThreadId() == main; };
    engine.isMainThread();
    engine.frameCount = [] { return frames; };
    engine.targetFrameRate = [] { return rate; };
    engine.setTargetFrameRate = [](int value) { rate = value; };
    engine.vSyncCount = [] { return sync; };
    engine.setVSyncCount = [](int value) { sync = value; };
    engine.name = [](void* value) -> void* { return new std::wstring(static_cast<Object*>(value)->native->name); };
    engine.components = [](void* value, void*, bool, bool, bool, bool, void*) -> void* { return arrayOf(static_cast<Prefab*>(value)->parts); };
    engine.sharedMaterials = [](void* value) -> void* { return arrayOf({static_cast<Renderer*>(value)->material}); };
    engine.spriteTexture = [](void* value) -> void* { return static_cast<Sprite*>(value)->picture; };
    engine.spriteVertices = [](void* value) -> void* {
        auto points = new Array{&objects, nullptr, 1, {}};
        std::memcpy(points->items, &static_cast<Sprite*>(value)->outline, sizeof(float));
        return points;
    };
    engine.spriteCoordinates = engine.spriteVertices;
    engine.spriteEdges = engine.spritePadding = [](void*, float (&)[4]) {};
    engine.textureProperties = [](void*) -> void* { static auto one = arrayOf({nullptr}); return one; };
    engine.materialTexture = [](void* value, int) -> void* { return static_cast<Material*>(value)->main; };
    engine.setMaterialTexture = [](void* value, int, void* picture) { static_cast<Material*>(value)->main = static_cast<Object*>(picture); };
    engine.textureWidth = [](void* value) { return static_cast<Object*>(value)->native->width; };
    engine.textureHeight = [](void* value) { return static_cast<Object*>(value)->native->height; };
    engine.textureFormat = [](void* value) { return static_cast<Object*>(value)->native->format; };
    engine.mipCount = [](void* value) { return static_cast<Object*>(value)->native->mips; };
    engine.copyTexture = [](void* from, void* to) { static_cast<Object*>(to)->native->pixels = static_cast<Object*>(from)->native->pixels; ++copies; };
    engine.textData = [](void* value) -> void* { return static_cast<Object*>(value)->native->text.data(); };
    engine.textSize = [](void* value) { return static_cast<int64_t>(static_cast<Object*>(value)->native->text.size()); };
    engine.allObjects = [](void*) -> void* { return arrayOf({images.begin(), images.end()}); };
}
}
