#pragma once
#include "journal.hpp"
#include "vm.hpp"

// Which bundle the game gets when it asks for one of its own, and how a bundle it already holds follows
// a patch.
//
// The game keeps a managed wrapper for every bundle it loaded. A patch unloads the native bundle behind
// the wrapper, loads the new one and puts that one in its place, so the game goes on reading from and
// finally releases what it has. Objects on screen survive the change; refresh.hpp brings them up to date.
namespace ark {
// Whether the engine calls that a patch needs are there. Without them bundles are only redirected.
extern bool canSwap;
// Set while the next frame has something to do in advanceBundles.
extern std::atomic_bool bundlesWaiting;

void useManifest(Manifest manifest);
// Builds the lookup from the manifest. Whoever comes second waits for the first.
void prepareTargets();
// `live`: open bundles follow a patch. Otherwise the game gets the new version when it next opens the
// bundle. `refresh`: what is on screen follows too. `patience`: milliseconds an open bundle waits for the
// game to stop loading before it is left to the next opening as well.
void setPatching(bool live, bool refresh, unsigned long long patience = 20'000);
// Keeps the bundle with the game's cursor from it, which leaves the system's cursor.
void refuseCursor(bool refuse);

// What the engine calls run instead.
void* loadBundle(void* path, uint32_t crc, uint64_t offset);
void* loadBundleAsync(void* path, uint32_t crc, uint64_t offset);
void* finishedBundle(void* request);
void unloadBundle(void* bundle, bool destroyObjects);
void* loadAsset(void* bundle, void* name, void* type);
void* loadAssetAsync(void* bundle, void* name, void* type);
void* loadSubAssets(void* bundle, void* name, void* type);
void* loadSubAssetsAsync(void* bundle, void* name, void* type);

// Any thread. The next frames swap what is loaded; a later patch wins over one that is still waiting.
void applyPatch(const Manifest& patch);
// Drops all patches: every bundle goes back to its target of the launch, whose files were verified then.
void restoreLaunch();
// Main thread, once a frame. Does a few milliseconds of work at most.
void advanceBundles();

void describeBundles(Fields& status);
std::string describeLoaded(bool withAssets);
}
