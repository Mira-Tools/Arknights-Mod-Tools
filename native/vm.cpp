#include "vm.hpp"

namespace ark {
Vm vm;
Engine engine;
void* runtimeDomain = nullptr;
std::atomic_bool detaching = false;
size_t nativeOffset = 0;

namespace {
template<class T> void bind(HMODULE module, T& slot, const char* name) { slot = reinterpret_cast<T>(GetProcAddress(module, name)); }
template<class T> void require(HMODULE module, T& slot, const char* name) {
    bind(module, slot, name);
    if (!slot) throw std::runtime_error(std::string("Required IL2CPP export is missing: ") + name);
}
template<class T> void call(T& slot, const char* name) { slot = reinterpret_cast<T>(vm.resolve(name)); }
}

void bindStartup(HMODULE module) {
    require(module, vm.domainGet, "il2cpp_domain_get");
    require(module, vm.threadCurrent, "il2cpp_thread_current");
    require(module, vm.threadAttach, "il2cpp_thread_attach");
    require(module, vm.threadDetach, "il2cpp_thread_detach");
}
void bindVm(HMODULE module) {
    require(module, vm.resolve, "il2cpp_resolve_icall");
    require(module, vm.stringChars, "il2cpp_string_chars");
    require(module, vm.stringLength, "il2cpp_string_length");
    require(module, vm.stringNew, "il2cpp_string_new_utf16");
    require(module, vm.handleNew, "il2cpp_gchandle_new");
    require(module, vm.handleWeak, "il2cpp_gchandle_new_weakref");
    require(module, vm.handleTarget, "il2cpp_gchandle_get_target");
    require(module, vm.handleFree, "il2cpp_gchandle_free");
    require(module, vm.assemblies, "il2cpp_domain_get_assemblies");
    require(module, vm.image, "il2cpp_assembly_get_image");
    require(module, vm.classFromName, "il2cpp_class_from_name");
    require(module, vm.methodFromName, "il2cpp_class_get_method_from_name");
    bind(module, vm.fieldFromName, "il2cpp_class_get_field_from_name");
    bind(module, vm.fieldOffset, "il2cpp_field_get_offset");
    bind(module, vm.methodName, "il2cpp_method_get_name");
    bind(module, vm.objectClass, "il2cpp_object_get_class");
    bind(module, vm.className, "il2cpp_class_get_name");
    bind(module, vm.classSpace, "il2cpp_class_get_namespace");
    bind(module, vm.classParent, "il2cpp_class_get_parent");
    bind(module, vm.classRank, "il2cpp_class_get_rank");
    bind(module, vm.classFields, "il2cpp_class_get_fields");
    bind(module, vm.isValueType, "il2cpp_class_is_valuetype");
    bind(module, vm.elementClass, "il2cpp_class_get_element_class");
    bind(module, vm.classType, "il2cpp_class_get_type");
    bind(module, vm.fieldFlags, "il2cpp_field_get_flags");
    bind(module, vm.fieldType, "il2cpp_field_get_type");
    bind(module, vm.typeKind, "il2cpp_type_get_type");
    bind(module, vm.typeClass, "il2cpp_class_from_type");
    bind(module, vm.typeObject, "il2cpp_type_get_object");
    bind(module, vm.arrayLength, "il2cpp_array_length");
    bind(module, vm.elementSize, "il2cpp_array_element_size");
    bind(module, vm.arrayHeader, "il2cpp_array_object_header_size");
    bind(module, vm.objectHeader, "il2cpp_object_header_size");
}
void bindEngine() {
    call(engine.contains, "UnityEngine.AssetBundle::Contains");
    call(engine.isDone, "UnityEngine.AsyncOperation::get_isDone");
    call(engine.requestedAsset, "UnityEngine.AssetBundleRequest::GetResult");
    call(engine.isLoading, "UnityEngine.Application::get_isLoadingLevel");
    call(engine.isMainThread, "UnityEngine.Object::CurrentThreadIsMainThread");
    call(engine.frameCount, "UnityEngine.Time::get_frameCount");
    call(engine.targetFrameRate, "UnityEngine.Application::get_targetFrameRate");
    call(engine.setTargetFrameRate, "UnityEngine.Application::set_targetFrameRate");
    call(engine.vSyncCount, "UnityEngine.QualitySettings::get_vSyncCount");
    call(engine.setVSyncCount, "UnityEngine.QualitySettings::set_vSyncCount");
    call(engine.textureMemory, "UnityEngine.Texture::get_currentTextureMemory");
    call(engine.allocatedMemory, "UnityEngine.Profiling.Profiler::GetTotalAllocatedMemoryLong");
    call(engine.screenWidth, "UnityEngine.Screen::get_width");
    call(engine.screenHeight, "UnityEngine.Screen::get_height");
    call(engine.setResolution, "UnityEngine.Screen::SetResolution");
    call(engine.name, "UnityEngine.Object::GetName");
    call(engine.components, "UnityEngine.GameObject::GetComponentsInternal");
    call(engine.gameObject, "UnityEngine.Component::get_gameObject");
    call(engine.sharedMaterials, "UnityEngine.Renderer::GetSharedMaterialArray");
    call(engine.rendererSprite, "UnityEngine.SpriteRenderer::get_sprite");
    call(engine.setRendererSprite, "UnityEngine.SpriteRenderer::set_sprite");
    call(engine.spriteTexture, "UnityEngine.Sprite::get_texture");
    call(engine.spriteVertices, "UnityEngine.Sprite::get_vertices");
    call(engine.spriteCoordinates, "UnityEngine.Sprite::get_uv");
    call(engine.spriteEdges, "UnityEngine.Sprite::GetOuterUVs_Injected");
    call(engine.spritePadding, "UnityEngine.Sprite::GetPadding_Injected");
    call(engine.textureProperties, "UnityEngine.Material::GetTexturePropertyNameIDs");
    call(engine.materialTexture, "UnityEngine.Material::GetTextureImpl");
    call(engine.setMaterialTexture, "UnityEngine.Material::SetTextureImpl");
    call(engine.textureWidth, "UnityEngine.Texture::GetDataWidth");
    call(engine.textureHeight, "UnityEngine.Texture::GetDataHeight");
    call(engine.textureFormat, "UnityEngine.Texture2D::get_format");
    call(engine.mipCount, "UnityEngine.Texture::get_mipmapCount");
    call(engine.copyTexture, "UnityEngine.Graphics::CopyTexture_Full");
    call(engine.textData, "UnityEngine.TextAsset::GetDataPtr");
    call(engine.textSize, "UnityEngine.TextAsset::GetDataSize");
    call(engine.allObjects, "UnityEngine.ResourcesAPIInternal::FindObjectsOfTypeAll");
}
void* findClass(const char* space, const char* name) {
    size_t count = 0;
    const auto all = vm.assemblies(runtimeDomain, &count);
    for (size_t i = 0; i < count; ++i) if (const auto found = vm.classFromName(vm.image(all[i]), space, name)) return found;
    return nullptr;
}

RuntimeThread::RuntimeThread() {
    if (detaching.load() || !runtimeDomain || !vm.threadCurrent || !vm.threadAttach || !vm.threadDetach) return;
    if (vm.threadCurrent()) ready = true;
    else { owned = vm.threadAttach(runtimeDomain); ready = owned != nullptr; }
}
RuntimeThread::~RuntimeThread() { if (owned && !detaching.load()) vm.threadDetach(owned); }

Managed::Managed(void* object, bool weak) {
    RuntimeThread thread;
    if (!thread) throw std::runtime_error("Could not register an IL2CPP resource thread");
    handle = weak ? vm.handleWeak(object, false) : vm.handleNew(object, false);
    if (!handle) throw std::runtime_error("Could not retain a runtime resource");
}
Managed::~Managed() { if (!detaching.load()) { RuntimeThread thread; if (thread) vm.handleFree(handle); } }
void* Managed::get() const { RuntimeThread thread; return thread ? vm.handleTarget(handle) : nullptr; }

std::wstring text(void* string) {
    if (!string) return {};
    const auto length = vm.stringLength(string);
    return length > 0 ? std::wstring(vm.stringChars(string), length) : std::wstring();
}
}
