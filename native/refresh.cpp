#include "refresh.hpp"
#include <cstring>
#include <string_view>

namespace ark {
namespace {
enum class Kind { Plain, Array, Texture, Sprite, Material, GameObject, SpriteRenderer, Renderer, Script, Model, Component, Ignored };
struct Shape { Kind kind = Kind::Ignored; std::vector<size_t> references; };
constexpr size_t stepLimit = 300'000, depthLimit = 200;

std::string fullName(void* type) {
    const std::string space = vm.classSpace(type), name = vm.className(type);
    return space.empty() ? name : space + "." + name;
}
Kind kindOf(void* type) {
    if (vm.classRank(type)) return Kind::Array;
    static const std::map<std::string_view, Kind> known = {
        {"UnityEngine.Texture2D", Kind::Texture}, {"UnityEngine.Sprite", Kind::Sprite}, {"UnityEngine.Material", Kind::Material},
        {"UnityEngine.GameObject", Kind::GameObject}, {"UnityEngine.SpriteRenderer", Kind::SpriteRenderer}, {"UnityEngine.Renderer", Kind::Renderer},
        {"Spine.Unity.SkeletonDataAsset", Kind::Model}, {"UnityEngine.MonoBehaviour", Kind::Script}, {"UnityEngine.ScriptableObject", Kind::Script},
        {"UnityEngine.Component", Kind::Component}, {"UnityEngine.Object", Kind::Ignored}, {"System.Delegate", Kind::Ignored}};
    for (auto current = type; current; current = vm.classParent(current)) if (const auto found = known.find(fullName(current)); found != known.end()) return found->second;
    // Values the game computes at run time: a loaded skeleton, delegates, reflection.
    const std::string space = vm.classSpace(type);
    if (space == "Spine" || (space.starts_with("System") && space != "System.Collections.Generic")) return Kind::Ignored;
    return Kind::Plain;
}
// Offsets of all references in an object of a class, those inside of its structures included.
void collect(void* type, size_t base, std::vector<size_t>& offsets, int nesting) {
    enum { Static = 0x10, String = 0x0e, Structure = 0x11, Class = 0x12, ArrayOf = 0x14, Generic = 0x15, Object = 0x1c, Vector = 0x1d };
    for (auto current = type; current; current = vm.classParent(current)) {
        const std::string name = fullName(current);
        if (name == "UnityEngine.MonoBehaviour" || name == "UnityEngine.ScriptableObject" || name == "UnityEngine.Object" || name == "System.Object" || name == "System.ValueType") break;
        void* iterator = nullptr;
        while (const auto field = vm.classFields(current, &iterator)) {
            if (vm.fieldFlags(field) & Static) continue;
            const auto kind = vm.typeKind(vm.fieldType(field));
            const auto offset = base + vm.fieldOffset(field);
            if (kind == Class || kind == ArrayOf || kind == Object || kind == Vector) offsets.push_back(offset);
            else if (kind == Structure || kind == Generic) {
                const auto inner = vm.typeClass(vm.fieldType(field));
                if (!inner) continue;
                if (!vm.isValueType(inner)) offsets.push_back(offset);
                // Offsets in a structure count from the header it has when boxed.
                else if (nesting < 8) collect(inner, offset - vm.objectHeader(), offsets, nesting + 1);
            }
        }
    }
}
const Shape& shapeOf(void* type) {
    static std::map<void*, Shape> shapes;
    const auto [entry, added] = shapes.try_emplace(type);
    auto& shape = entry->second;
    if (added) {
        shape.kind = kindOf(type);
        if (shape.kind == Kind::Plain || shape.kind == Kind::Script) collect(type, 0, shape.references, 0);
    }
    return shape;
}
void* at(void* object, size_t offset) { return *reinterpret_cast<void**>(static_cast<char*>(object) + offset); }
void* element(void* array, uint32_t index) { return at(array, vm.arrayHeader() + index * sizeof(void*)); }
void* fieldValue(void* type, void* object, const char* name) {
    const auto field = vm.fieldFromName(type, name);
    return field ? at(object, vm.fieldOffset(field)) : nullptr;
}
void* fieldValue(void* object, const char* name) { return fieldValue(vm.objectClass(object), object, name); }
bool alive(void* object) { return object && nativeOf(object); }
bool sameNumbers(void* left, void* right, size_t size) {
    const auto length = left && right ? vm.arrayLength(left) : 0;
    return length && length == vm.arrayLength(right) &&
        !std::memcmp(static_cast<char*>(left) + vm.arrayHeader(), static_cast<char*>(right) + vm.arrayHeader(), length * size);
}
// Whether two sprites show the same part of their textures in the same place. The sprite of a replaced
// illustration shows its whole rectangle, the game's own only the outline of the original art.
bool sameOutline(void* left, void* right) {
    if (!engine.spriteVertices || !engine.spriteCoordinates || !engine.spriteEdges || !engine.spritePadding) return false;
    float edges[2][4]{}, padding[2][4]{};
    engine.spriteEdges(left, edges[0]); engine.spriteEdges(right, edges[1]);
    engine.spritePadding(left, padding[0]); engine.spritePadding(right, padding[1]);
    constexpr size_t point = 2 * sizeof(float);
    return !std::memcmp(edges[0], edges[1], sizeof(edges[0])) && !std::memcmp(padding[0], padding[1], sizeof(padding[0])) &&
        sameNumbers(engine.spriteVertices(left), engine.spriteVertices(right), point) && sameNumbers(engine.spriteCoordinates(left), engine.spriteCoordinates(right), point);
}
bool sameText(void* left, void* right) {
    if (!alive(left) || !alive(right)) return false;
    if (nativeOf(left) == nativeOf(right)) return true;
    const auto size = engine.textSize(left);
    return size > 0 && size == engine.textSize(right) && !std::memcmp(engine.textData(left), engine.textData(right), static_cast<size_t>(size));
}
// Objects a page shows besides materials: their class, the field that holds the picture and its setter.
struct Picture {
    void* type = nullptr;
    size_t offset = 0, packed = 0;
    const void* setter = nullptr;
    Picture(const char* name, const char* field, const char* set) {
        type = findClass("UnityEngine.UI", name);
        const auto place = type ? vm.fieldFromName(type, field) : nullptr;
        if (!place) return;
        offset = vm.fieldOffset(place);
        setter = vm.methodFromName(type, set, 1);
        // The game's UI can draw a sprite from a copy in an atlas of its own.
        if (const auto atlas = vm.fieldFromName(type, "m_PackIntoRuntimeAtlas")) packed = vm.fieldOffset(atlas);
    }
};
void* liveObjects(void* type) { return engine.allObjects && vm.classType && type ? engine.allObjects(vm.typeObject(vm.classType(type))) : nullptr; }
}

bool Refresh::available() {
    return nativeOffset && vm.fieldFromName && vm.fieldOffset && vm.objectClass && vm.className && vm.classSpace && vm.classParent && vm.classRank && vm.classFields &&
        vm.isValueType && vm.elementClass && vm.classType && vm.fieldFlags && vm.fieldType && vm.typeKind && vm.typeClass && vm.typeObject && vm.arrayLength &&
        vm.elementSize && vm.arrayHeader && vm.objectHeader && engine.name && engine.components && engine.sharedMaterials && engine.spriteTexture &&
        engine.textureProperties && engine.materialTexture && engine.textureWidth && engine.textureHeight && engine.textureFormat && engine.mipCount &&
        engine.copyTexture && engine.textData && engine.textSize;
}
void Refresh::pair(void* shown, void* fresh) { visit(shown, fresh); }

// Pointers stay in local variables here: the collector finds them on this stack, not in a container.
void Refresh::visit(void* shown, void* fresh) {
    if (!shown || !fresh || shown == fresh || cut) return;
    if (++steps > stepLimit || depth > depthLimit) { cut = true; return; }
    struct Level { size_t& depth; ~Level() { --depth; } } level{++depth};
    const auto type = vm.objectClass(shown);
    if (type != vm.objectClass(fresh)) { ++mismatches; return; }
    const auto& shape = shapeOf(type);
    if (shape.kind == Kind::Ignored) return;
    if (shape.kind == Kind::Array) return visitArray(shown, fresh);
    if (shape.kind == Kind::Plain) { if (seen.insert(shown).second) visitFields(type, shown, fresh); return; }
    const auto native = nativeOf(shown), successor = nativeOf(fresh);
    if (!native || !successor || native == successor) return;
    if (shape.kind == Kind::Texture) return visitTexture(shown, fresh);
    if (!seen.insert(native).second) return;
    switch (shape.kind) {
    case Kind::Sprite:
        sprites.try_emplace(native, Pair{strong(shown), strong(fresh), successor, sameOutline(shown, fresh)});
        if (const auto texture = engine.spriteTexture(shown); alive(texture) && !sprites.at(native).alike) reshaped.insert(nativeOf(texture));
        return visit(engine.spriteTexture(shown), engine.spriteTexture(fresh));
    case Kind::Material: return visitMaterial(shown, fresh);
    case Kind::GameObject: return visitGameObject(shown, fresh);
    case Kind::SpriteRenderer: if (engine.rendererSprite) visit(engine.rendererSprite(shown), engine.rendererSprite(fresh)); [[fallthrough]];
    case Kind::Renderer: return visit(engine.sharedMaterials(shown), engine.sharedMaterials(fresh));
    case Kind::Model: return visitModel(type, shown, fresh);
    case Kind::Script: return visitFields(type, shown, fresh);
    default: return;
    }
}
void Refresh::visitArray(void* shown, void* fresh) {
    const auto type = vm.objectClass(shown);
    const auto length = vm.arrayLength(shown);
    if (length != vm.arrayLength(fresh)) { ++mismatches; return; }
    const auto item = vm.elementClass(type);
    if (!vm.isValueType(item)) {
        for (uint32_t i = 0; i < length; ++i) visit(element(shown, i), element(fresh, i));
        return;
    }
    std::vector<size_t> offsets;
    collect(item, 0, offsets, 0);
    if (offsets.empty()) return;
    const size_t size = vm.elementSize(type), start = vm.arrayHeader() - vm.objectHeader();
    for (uint32_t i = 0; i < length && !cut; ++i)
        for (const auto offset : offsets) visit(at(shown, start + i * size + offset), at(fresh, start + i * size + offset));
}
void Refresh::visitFields(void* type, void* shown, void* fresh) {
    for (const auto offset : shapeOf(type).references) visit(at(shown, offset), at(fresh, offset));
}
void Refresh::visitGameObject(void* shown, void* fresh) {
    static const auto component = findClass("UnityEngine", "Component");
    if (!component) return;
    const auto type = vm.typeObject(vm.classType(component));
    const auto left = engine.components(shown, type, true, true, true, false, nullptr), right = engine.components(fresh, type, true, true, true, false, nullptr);
    if (!left || !right) return;
    // A field that names a part of this object has nothing to add to its components.
    if (engine.gameObject) for (uint32_t i = 0, count = vm.arrayLength(left); i < count; ++i)
        if (const auto owner = element(left, i) ? engine.gameObject(element(left, i)) : nullptr) seen.insert(nativeOf(owner));
    visitArray(left, right);
}
void Refresh::visitMaterial(void* shown, void* fresh) {
    const auto properties = engine.textureProperties(shown);
    if (!properties) return;
    for (uint32_t i = 0, count = vm.arrayLength(properties); i < count; ++i) {
        const auto property = reinterpret_cast<int*>(static_cast<char*>(properties) + vm.arrayHeader())[i];
        const auto texture = engine.materialTexture(shown, property);
        if (!texture) continue;
        uses.push_back({strong(shown), property, nativeOf(texture)});
        visit(texture, engine.materialTexture(fresh, property));
    }
}
// Textures of a model belong to its atlas, and the atlas to its skeleton.
void Refresh::visitModel(void* type, void* shown, void* fresh) {
    const auto atlases = fieldValue(type, shown, "atlasAssets"), successors = fieldValue(type, fresh, "atlasAssets");
    bool same = atlases && successors && vm.arrayLength(atlases) == vm.arrayLength(successors) &&
        sameText(fieldValue(type, shown, "skeletonJSON"), fieldValue(type, fresh, "skeletonJSON"));
    for (uint32_t i = 0; same && i < vm.arrayLength(atlases); ++i) {
        const auto atlas = element(atlases, i), successor = element(successors, i);
        same = atlas && successor && sameText(fieldValue(atlas, "atlasFile"), fieldValue(successor, "atlasFile"));
    }
    for (uint32_t i = 0; atlases && i < vm.arrayLength(atlases); ++i) {
        const auto atlas = element(atlases, i);
        const auto materials = atlas ? fieldValue(atlas, "materials") : nullptr;
        if (!materials) continue;
        if (same) { visit(materials, fieldValue(element(successors, i), "materials")); continue; }
        for (uint32_t j = 0; j < vm.arrayLength(materials); ++j) {
            const auto material = element(materials, j);
            const auto properties = material && nativeOf(material) ? engine.textureProperties(material) : nullptr;
            for (uint32_t k = 0; properties && k < vm.arrayLength(properties); ++k)
                if (const auto texture = engine.materialTexture(material, reinterpret_cast<int*>(static_cast<char*>(properties) + vm.arrayHeader())[k])) fixed.insert(nativeOf(texture));
        }
    }
    if (!same) ++mismatches;
}
void Refresh::visitTexture(void* shown, void* fresh) {
    const auto native = nativeOf(shown), successor = nativeOf(fresh);
    if (const auto known = textures.find(native); known != textures.end()) {
        if (known->second.counterpart != successor) fixed.insert(native);  // No telling which one it is.
        return;
    }
    if (text(engine.name(shown)) != text(engine.name(fresh))) { ++mismatches; return; }
    const bool alike = engine.textureWidth(shown) == engine.textureWidth(fresh) && engine.textureHeight(shown) == engine.textureHeight(fresh) &&
        engine.textureFormat(shown) == engine.textureFormat(fresh) && engine.mipCount(shown) == engine.mipCount(fresh);
    textures.emplace(native, Pair{strong(shown), strong(fresh), successor, alike});
}
// The sprite to show instead of one on screen, or null when that one may stay or nothing fits.
void* Refresh::freshSprite(void* native, bool packed, const std::set<void*>& replaced) const {
    const auto found = sprites.find(native);
    if (found == sprites.end()) return nullptr;
    const auto shown = found->second.shown->get(), fresh = found->second.fresh->get();
    const auto texture = alive(shown) ? engine.spriteTexture(shown) : nullptr;
    // A sprite that lost its texture would empty the picture.
    if (!alive(texture) || !alive(fresh) || !alive(engine.spriteTexture(fresh))) return nullptr;
    const auto known = textures.find(nativeOf(texture));
    if (known == textures.end() || fixed.contains(known->first)) return nullptr;
    return packed || replaced.contains(known->first) ? fresh : nullptr;
}
// UI pictures and sprite renderers hold their picture themselves.
void Refresh::replaceInUi(const std::set<void*>& replaced, std::set<void*>& done, size_t& pictures) {
    static const Picture image("Image", "m_Sprite", "set_sprite"), raw("RawImage", "m_Texture", "set_texture");
    const auto each = [&](const Picture& picture, const auto& successorOf) {
        const auto all = picture.setter ? liveObjects(picture.type) : nullptr;
        for (uint32_t i = 0; all && i < vm.arrayLength(all); ++i) {
            const auto object = element(all, i);
            const auto shown = alive(object) ? at(object, picture.offset) : nullptr;
            const bool packed = picture.packed && object && *(static_cast<char*>(object) + picture.packed);
            void* argument = alive(shown) ? successorOf(shown, packed) : nullptr;
            if (!argument) continue;
            void* exception = nullptr;
            vm.invoke(picture.setter, object, &argument, &exception);
            if (!exception) ++pictures;
        }
    };
    const auto spriteFor = [&](void* shown, bool packed) {
        const auto fresh = freshSprite(nativeOf(shown), packed, replaced);
        if (fresh) done.insert(nativeOf(engine.spriteTexture(shown)));
        return fresh;
    };
    if (!sprites.empty()) each(image, spriteFor);
    if (replaced.empty()) return;
    each(raw, [&](void* shown, bool) -> void* {
        if (!replaced.contains(nativeOf(shown))) return nullptr;
        done.insert(nativeOf(shown));
        return textures.at(nativeOf(shown)).fresh->get();
    });
    static const auto renderer = findClass("UnityEngine", "SpriteRenderer");
    const auto all = engine.rendererSprite && engine.setRendererSprite ? liveObjects(renderer) : nullptr;
    for (uint32_t i = 0; all && i < vm.arrayLength(all); ++i) {
        const auto object = element(all, i);
        const auto shown = alive(object) ? engine.rendererSprite(object) : nullptr;
        if (const auto sprite = alive(shown) ? spriteFor(shown, false) : nullptr) { engine.setRendererSprite(object, sprite); ++pictures; }
    }
}
Refresh::Outcome Refresh::apply() {
    Outcome outcome;
    if (cut) { outcome.left = 1; return outcome; }
    outcome.left = mismatches;
    std::set<void*> replaced, done;
    for (const auto& [native, pair] : textures) {
        const auto shown = pair.shown->get(), fresh = pair.fresh->get();
        // A page that closed meanwhile took its textures with it.
        if (!shown || nativeOf(shown) != native) continue;
        if (fixed.contains(native) || !fresh || nativeOf(fresh) != pair.counterpart) ++outcome.left;
        else if (pair.alike && !reshaped.contains(native)) { engine.copyTexture(fresh, shown); ++outcome.copied; }
        else replaced.insert(native);
    }
    if (engine.setMaterialTexture) for (const auto& use : uses) {
        const auto material = replaced.contains(use.texture) ? use.material->get() : nullptr;
        // The game may have given the material another texture since.
        const auto texture = alive(material) ? engine.materialTexture(material, use.property) : nullptr;
        if (!alive(texture) || nativeOf(texture) != use.texture) continue;
        engine.setMaterialTexture(material, use.property, textures.at(use.texture).fresh->get());
        done.insert(use.texture);
        ++outcome.replaced;
    }
    replaceInUi(replaced, done, outcome.replaced);
    outcome.usesFresh = outcome.replaced > 0;
    for (const auto texture : replaced) if (!done.contains(texture)) ++outcome.left;
    return outcome;
}
}
