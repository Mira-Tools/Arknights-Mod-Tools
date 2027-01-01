#pragma once
#include "vm.hpp"
#include <map>
#include <set>
#include <vector>

namespace ark {
// Shows a new generation of a bundle's assets in what the game has already put on screen.
//
// A rebuilt bundle keeps the object graph of the original, so an asset and its successor are read side
// by side and every texture meets its counterpart. A counterpart of the same name, size, format and mip
// count is copied over the shown texture, which every user of it sees at once. One of another size, or
// one whose sprite shows another part of it, takes its place in materials, sprites and UI pictures.
// Textures of a Spine model are left alone when its skeleton or atlas differs: they fit no other. The
// model then changes with the next page.
//
// Main thread only. Frames may pass between the comparison and `apply`, in which the game can destroy
// objects of either side. What does not match or is gone stays as it is and is counted.
class Refresh {
public:
    struct Outcome { size_t copied = 0, replaced = 0, left = 0; bool usesFresh = false; };
    static bool available();
    void pair(void* shown, void* fresh);
    Outcome apply();
private:
    struct Pair { std::shared_ptr<Managed> shown, fresh; void* counterpart; bool alike; };
    struct Use { std::shared_ptr<Managed> material; int property; void* texture; };
    void visit(void* shown, void* fresh);
    void visitArray(void* shown, void* fresh);
    void visitFields(void* type, void* shown, void* fresh);
    void visitGameObject(void* shown, void* fresh);
    void visitMaterial(void* shown, void* fresh);
    void visitModel(void* type, void* shown, void* fresh);
    void visitTexture(void* shown, void* fresh);
    void* freshSprite(void* native, bool packed, const std::set<void*>& replaced) const;
    void replaceInUi(const std::set<void*>& textures, std::set<void*>& done, size_t& pictures);

    std::map<void*, Pair> textures, sprites;  // by the native object of the shown one
    std::vector<Use> uses;
    std::set<void*> seen, fixed, reshaped;  // `fixed` textures must not change, `reshaped` ones not be copied
    size_t steps = 0, depth = 0, mismatches = 0;
    bool cut = false;  // too much to compare: no telling what was missed
};
}
