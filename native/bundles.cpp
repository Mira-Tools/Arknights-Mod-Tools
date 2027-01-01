#include "bundles.hpp"
#include "refresh.hpp"
#include <algorithm>
#include <deque>
#include <mutex>

namespace ark {
bool canSwap = false;
std::atomic_bool bundlesWaiting = false;
namespace {
// What tells an original from the one an update puts in its place while the game runs.
struct FileStamp { uint64_t size = 0, written = 0; bool operator==(const FileStamp&) const = default; };
FileStamp stampOf(const fs::path& file) {
    WIN32_FILE_ATTRIBUTE_DATA info{};
    if (!GetFileAttributesExW(file.c_str(), GetFileExInfoStandard, &info)) return {};
    return {(uint64_t(info.nFileSizeHigh) << 32) | info.nFileSizeLow, (uint64_t(info.ftLastWriteTime.dwHighDateTime) << 32) | info.ftLastWriteTime.dwLowDateTime};
}
struct Target {
    const fs::path file;
    const std::string version;
    const FileStamp original;
    Target(const Entry& entry) : file(entry.replacement), version(entry.replacementHash), original(stampOf(entry.source)) {}
    // The path as the game's strings are. Made when it is first needed: most bundles never are.
    void* path() {
        std::lock_guard lock(mutex);
        if (!name) {
            const auto value = file.wstring();
            const auto object = vm.stringNew(value.data(), static_cast<int32_t>(value.size()));
            if (!object) throw std::runtime_error("Could not create a resource path");
            name = strong(object);
        }
        return name->get();
    }
private:
    std::mutex mutex;
    std::shared_ptr<Managed> name;
};
using TargetRef = std::shared_ptr<Target>;

// An asset the game read, with every generation of it that may still be on screen.
struct Read { std::wstring name; std::shared_ptr<Managed> type; std::vector<std::shared_ptr<Managed>> results; };
struct Request { std::shared_ptr<Managed> object; size_t read; };
// Assets still to be read from a new bundle, and what comparing them brought so far.
struct Renewal { std::vector<size_t> reads; std::vector<std::pair<size_t, std::shared_ptr<Managed>>> fresh; Refresh refresh; };
// A bundle the game holds. Only the main thread touches what follows its names.
struct Loaded {
    std::shared_ptr<Managed> object;
    std::wstring source, name;
    TargetRef target;
    // After a swap: the wrapper Unity made for the open bundle. Unity clears that one when it closes the
    // bundle, not the one the game holds.
    std::shared_ptr<Managed> owner;
    bool outdated = false;                   // what is on screen came from an earlier bundle
    ULONGLONG since = 0;                     // of the last swap
    bool unpaired = false;                   // the game read assets here that are not followed
    std::vector<Read> reads;
    std::map<std::pair<std::wstring, void*>, size_t> readOf;  // by asset and type
    std::vector<Request> requests;
    std::unique_ptr<Renewal> renewal;
};
using LoadedRef = std::shared_ptr<Loaded>;
struct Pending { std::shared_ptr<Managed> object; std::wstring source; TargetRef target; };
struct Seen {
    bool replaced = false;
    int64_t first = 0, last = 0;
    size_t loads = 0, reads = 0;
    std::vector<std::wstring> assets;
    std::weak_ptr<Loaded> loaded;
};
struct Patch { size_t bundles = 0, loaded = 0, swapped = 0, failed = 0, copied = 0, replaced = 0, left = 0, renewing = 0; int64_t at = 0; };
struct Failure { std::wstring bundle; std::string reason; };
struct Waiting { std::wstring source; ULONGLONG since; };

std::mutex mutex;  // guards what follows, up to the counters
Manifest startupManifest;
std::map<std::wstring, TargetRef> targets, launchTargets;
std::set<std::wstring> logicalNames;  // of bundles that have a target, or lost it to an update
std::map<void*, LoadedRef> loaded;
std::map<std::wstring, std::weak_ptr<Loaded>> bySource;
std::map<void*, Pending> creating;
std::map<std::wstring, Seen> seen;
std::deque<Waiting> waiting;
std::deque<Failure> failures;
Patch lastPatch;
fs::path lastPatchFile;
size_t totalLoads = 0, redirectedLoads = 0, outdatedLoads = 0, failedLoads = 0, updatedOriginals = 0, refusedCursors = 0, patches = 0;

std::atomic_size_t hookErrors = 0;
std::atomic_bool cursorRefused = false;
std::vector<std::weak_ptr<Loaded>> watched;  // main thread: bundles with requests under way
constexpr size_t seenLimit = 512, assetLimit = 32, failureLimit = 16, readLimit = 1024;
constexpr double frameBudget = 2.0;  // milliseconds
bool liveSwap = true, screenRefresh = false;
ULONGLONG patience = 0;

// Whatever goes wrong in here stays in here. An exception must not run through the game's frames, and
// the game's own call is made outside, once, whatever happens.
template<class Work> void attempt(const char* step, Work work) {
    std::string problem;
    try { work(); return; }
    catch (const std::exception& error) { problem = error.what(); }
    catch (...) { problem = "the game reported an exception"; }
    if (++hookErrors <= 50) journal(std::string("error: ") + step + ": " + problem);
}
void fail(const std::wstring& source, const std::string& reason) {
    std::lock_guard lock(mutex);
    ++failedLoads;
    failures.push_back({logicalPath(source), reason});
    if (failures.size() > failureLimit) failures.pop_front();
    journal("failed: " + utf8(logicalPath(source)) + ": " + reason);
}
bool onMainThread() { return !engine.isMainThread || engine.isMainThread(); }
bool alive(void* object) { return object && nativeOf(object); }
// Unity finishes reads of a bundle before it closes it, on this thread and with everything else in the
// queue. Reads of other bundles that lead into it lose what they have not reached. So a bundle is closed
// only while nothing at all is loaded.
bool quiet() {
    const auto reading = [](const auto& item) { const auto entry = item.lock(); return entry && !entry->requests.empty(); };
    return (!engine.isLoading || !engine.isLoading()) && std::none_of(watched.begin(), watched.end(), reading);
}
// `mutex` is held.
void setTarget(const std::wstring& source, const TargetRef& target) {
    if (target) { targets[source] = target; logicalNames.insert(logicalPath(source)); }
    else { targets.erase(source); logicalNames.erase(logicalPath(source)); }
}
bool sameVersion(const TargetRef& left, const TargetRef& right) { return left ? right && left->version == right->version : !right; }
TargetRef targetOf(const std::wstring& source) {
    std::lock_guard lock(mutex);
    const auto found = targets.find(source);
    return found == targets.end() ? nullptr : found->second;
}
// The game can update itself after the manifest was accepted. A bundle made from the earlier original
// does not belong to the new one, whose own is used until Mods are prepared for it.
TargetRef currentTarget(const std::wstring& source) {
    const auto target = targetOf(source);
    if (!target || stampOf(source) == target->original) return target;
    std::lock_guard lock(mutex);
    if (const auto found = targets.find(source); found != targets.end() && found->second == target) {
        targets.erase(found);
        ++updatedOriginals;
        journal("updated by the game: " + utf8(logicalPath(source)));
    }
    return nullptr;
}
std::wstring sourceOf(void* path, uint64_t offset) {
    static const auto data = normalized(startupManifest.game.parent_path() / L"Arknights_Data") + L"\\";
    if (!path || offset) return {};
    const auto length = vm.stringLength(path);
    if (length <= 0 || length > 32760) return {};
    auto key = normalized(std::wstring(vm.stringChars(path), length));
    return key.starts_with(data) ? key : std::wstring();
}
struct Choice { std::wstring source; TargetRef target; void* path = nullptr; };
Choice choose(void* path, uint64_t offset) {
    Choice choice;
    choice.source = sourceOf(path, offset);
    if (!choice.source.empty()) choice.target = currentTarget(choice.source);
    if (!choice.target) return choice;
    choice.path = choice.target->path();
    // Written before the bundle is opened: after a crash the last line names it.
    journal("loaded: " + utf8(logicalPath(choice.source)));
    return choice;
}
Seen& noteSeen(const std::wstring& name) {
    const auto now = unixTime();
    if (const auto found = seen.find(name); found != seen.end()) { found->second.last = now; return found->second; }
    if (seen.size() >= seenLimit) {
        auto oldest = seen.begin();
        const auto rank = [](const auto& item) { return std::pair(!item.second.loaded.expired(), item.second.last); };
        for (auto it = seen.begin(); it != seen.end(); ++it) if (rank(*it) < rank(*oldest)) oldest = it;
        seen.erase(oldest);
    }
    auto& entry = seen[name];
    entry.first = entry.last = now;
    return entry;
}
void remember(void* bundle, const Choice& choice) {
    if (choice.source.empty()) return;
    auto entry = std::make_shared<Loaded>();
    entry->object = weak(bundle); entry->source = choice.source; entry->name = logicalPath(choice.source); entry->target = choice.target;
    std::lock_guard lock(mutex);
    // Now and then: wrappers the game dropped without a release.
    if (++totalLoads % 128 == 0) {
        std::erase_if(loaded, [](const auto& item) { return item.second->object->get() != item.first; });
        std::erase_if(bySource, [](const auto& item) { return item.second.expired(); });
        std::erase_if(creating, [](const auto& item) { return item.second.object->get() != item.first; });
    }
    if (choice.target) ++redirectedLoads;
    else if (logicalNames.contains(entry->name)) ++outdatedLoads;
    auto& note = noteSeen(entry->name);
    note.replaced = choice.target != nullptr; note.loaded = entry; ++note.loads;
    bySource[choice.source] = entry;
    loaded.insert_or_assign(bundle, std::move(entry));
}
LoadedRef find(void* bundle) {
    std::lock_guard lock(mutex);
    const auto found = loaded.find(bundle);
    return found != loaded.end() && found->second->object->get() == bundle ? found->second : nullptr;
}
void watch(const LoadedRef& entry) {
    if (std::none_of(watched.begin(), watched.end(), [&](const auto& item) { return item.lock() == entry; })) watched.push_back(entry);
    bundlesWaiting = true;
}
void addResult(Read& read, void* result) {
    std::erase_if(read.results, [&](const auto& item) { const auto object = item->get(); return !alive(object) || object == result; });
    if (alive(result)) read.results.push_back(weak(result));
}
// Collects what the game's asynchronous reads brought.
void settle(Loaded& entry) {
    std::erase_if(entry.requests, [&](const Request& request) {
        const auto object = request.object->get();
        if (!object) return true;
        if (!engine.isDone || !engine.isDone(object)) return false;
        if (engine.requestedAsset) addResult(entry.reads[request.read], engine.requestedAsset(object));
        return true;
    });
}
// Prepares to read again what the game has read, from the new bundle, to compare it with what is on screen.
void renew(const LoadedRef& entry) {
    entry->outdated = false;
    const bool able = screenRefresh && Refresh::available();
    // A bundle without reads of its own lends its objects to others, out of sight from here.
    if (!able || entry->reads.empty() || entry->unpaired) { std::lock_guard lock(mutex); ++lastPatch.left; }
    if (!able || !alive(entry->object->get())) return;
    auto renewal = std::make_unique<Renewal>();
    for (size_t i = 0; i < entry->reads.size(); ++i) {
        std::erase_if(entry->reads[i].results, [](const auto& item) { return !alive(item->get()); });
        if (!entry->reads[i].results.empty()) renewal->reads.push_back(i);
    }
    if (!renewal->reads.empty()) entry->renewal = std::move(renewal);
}
// Whether the bundle behind the wrapper was closed. The wrapper then leads nowhere, at once: until
// something else is put there it must not point to what is gone.
bool closed(const Loaded& entry, void* bundle, void* owner) {
    if (alive(owner)) return false;
    if (entry.owner) nativeOf(bundle) = nullptr;
    return true;
}
// False when the bundle could not be closed, which changes nothing.
bool swap(const LoadedRef& entry, const TargetRef& next) {
    const auto bundle = entry->object->get(), owner = entry->owner ? entry->owner->get() : bundle;
    const auto previous = entry->target;
    // Made before anything is closed, since making a string can fail.
    void* const original = vm.stringNew(entry->source.data(), static_cast<int32_t>(entry->source.size()));
    void* const wanted = next ? next->path() : original;
    void* const former = previous ? previous->path() : original;
    // Objects on screen stay. Two bundles with the same contents cannot be open at once.
    engine.unload(bundle, false);
    if (!closed(*entry, bundle, owner)) return false;
    // Scripts may have run in there and released this very bundle.
    if (find(bundle) != entry) return true;
    if (next) journal("loaded: " + utf8(entry->name));
    auto taken = next;
    void* fresh = engine.loadBundle(wanted, 0, 0);
    if (!fresh) {
        fail(entry->source, "the patched bundle could not be loaded");
        taken = previous;
        fresh = engine.loadBundle(former, 0, 0);
        if (!fresh && previous) { taken = nullptr; fresh = engine.loadBundle(original, 0, 0); }
        std::lock_guard lock(mutex);
        ++lastPatch.failed;
        // A later patch may have come in between; its bundle is still to be tried.
        const auto found = targets.find(entry->source);
        if (sameVersion(found == targets.end() ? nullptr : found->second, next)) setTarget(entry->source, taken);
    }
    if (fresh) { nativeOf(bundle) = nativeOf(fresh); entry->owner = strong(fresh); }
    entry->target = taken;
    entry->outdated = true;
    entry->since = GetTickCount64();
    std::lock_guard lock(mutex);
    if (sameVersion(taken, next)) ++lastPatch.swapped;
    noteSeen(entry->name).replaced = taken != nullptr;
    if (!fresh) loaded.erase(bundle);
    return true;
}
// Reads and compares one asset, or applies the comparison. False when that was the last step.
bool advanceRenewal(const LoadedRef& entry) {
    auto& renewal = *entry->renewal;
    if (!renewal.reads.empty()) {
        const auto index = renewal.reads.back();
        renewal.reads.pop_back();
        auto& read = entry->reads[index];
        // Read at once. A read in the background would still be under way when the game releases the
        // bundle, and make it wait there for everything that is loaded.
        const auto fresh = engine.loadAsset(entry->object->get(), vm.stringNew(read.name.data(), static_cast<int32_t>(read.name.size())), read.type->get());
        if (!alive(fresh)) { std::lock_guard lock(mutex); ++lastPatch.left; return true; }
        renewal.fresh.emplace_back(index, weak(fresh));
        for (const auto& shown : read.results) if (const auto asset = shown->get(); alive(asset)) renewal.refresh.pair(asset, fresh);
        return true;
    }
    const auto done = std::move(entry->renewal);
    const auto outcome = done->refresh.apply();
    if (outcome.usesFresh) for (const auto& [read, asset] : done->fresh) addResult(entry->reads[read], asset->get());
    std::lock_guard lock(mutex);
    lastPatch.copied += outcome.copied; lastPatch.replaced += outcome.replaced; lastPatch.left += outcome.left;
    journal("refreshed: " + utf8(entry->name) + ": " + std::to_string(outcome.copied) + " copied, " + std::to_string(outcome.replaced) + " replaced, " + std::to_string(outcome.left) + " left");
    return false;
}
enum class Reading { Now, Later, Several };
void noteRead(const LoadedRef& entry, void* name, void* type, void* result, Reading how) {
    static std::map<void*, std::shared_ptr<Managed>> types;
    const auto asset = text(name);
    if (cursorRefused && asset.ends_with(L"pc_mouse_mgr")) journal("the game's cursor came through: " + utf8(entry->name));
    {
        std::lock_guard lock(mutex);
        auto& note = noteSeen(entry->name);
        ++note.reads;
        if (const auto known = std::find(note.assets.begin(), note.assets.end(), asset); known != note.assets.end()) note.assets.erase(known);
        else if (note.assets.size() >= assetLimit) note.assets.erase(note.assets.begin());
        note.assets.push_back(asset);
    }
    // Reads are followed for the refresh, and where nothing else tells that the game is loading.
    if (!canSwap || !liveSwap || (!screenRefresh && engine.isLoading) || !onMainThread()) return;
    if (how == Reading::Several) { entry->unpaired = true; return; }
    auto known = entry->readOf.find({asset, type});
    if (known == entry->readOf.end()) {
        if (entry->reads.size() >= readLimit) { entry->unpaired = true; return; }
        auto& kept = types[type];
        if (!kept) kept = strong(type);
        known = entry->readOf.emplace(std::pair(asset, type), entry->reads.size()).first;
        entry->reads.push_back({asset, kept, {}});
    }
    if (how == Reading::Now) return addResult(entry->reads[known->second], result);
    entry->requests.push_back({weak(result), known->second});
    watch(entry);
}
// The bundle behind a wrapper of the game. Unity destroys bundles by itself as well, all of them when the
// game ends, before the scripts that release them run. The wrapper of one that was swapped has to hear of it.
LoadedRef findOpen(void* bundle) {
    const auto entry = find(bundle);
    if (entry && entry->owner) closed(*entry, bundle, entry->owner->get());
    return entry;
}
void* readAsset(Engine::LoadAsset original, void* bundle, void* name, void* type, Reading how) {
    RuntimeThread thread;
    LoadedRef entry;
    if (thread) attempt("reading an asset", [&] { entry = findOpen(bundle); });
    void* result = original(bundle, name, type);
    if (entry && result) attempt("noting an asset", [&] { noteRead(entry, name, type, result, how); });
    return result;
}
}

void useManifest(Manifest manifest) { startupManifest = std::move(manifest); }
void prepareTargets() {
    static std::once_flag once;
    std::call_once(once, [] {
        std::map<std::wstring, TargetRef> made;
        std::set<std::wstring> names;
        for (const auto& entry : startupManifest.entries) {
            made.emplace_hint(made.end(), entry.key, std::make_shared<Target>(entry));
            names.insert(logicalPath(entry.key));
        }
        std::vector<Entry>().swap(startupManifest.entries);
        std::lock_guard lock(mutex);
        launchTargets = made;
        targets.swap(made);
        logicalNames.swap(names);
    });
}
void refuseCursor(bool refuse) { cursorRefused = refuse; }
// The game draws its cursor itself, from a prefab in a bundle of its own, init/mouse/pc_mouse_mgr.ab. It does
// without when the bundle cannot be opened. When only the prefab was refused, the cursor still appeared.
static bool holdsCursor(void* bundle) {
    if (engine.name) if (const auto name = engine.name(bundle); name && fs::path(text(name)).stem() == L"pc_mouse_mgr") return true;
    const auto holds = [&](const std::wstring& asset) { return engine.contains(bundle, vm.stringNew(asset.data(), static_cast<int32_t>(asset.size()))); };
    return engine.contains && holds(L"dyn/mouse/pc_mouse_mgr.prefab") && !holds(L"-");
}
void setPatching(bool live, bool refresh, unsigned long long wait) { liveSwap = live; screenRefresh = refresh; patience = wait; }

void* loadBundle(void* path, uint32_t crc, uint64_t offset) {
    RuntimeThread thread;
    Choice choice;
    if (thread) attempt("choosing a bundle", [&] { choice = choose(path, offset); });
    // Accepted manifests own immutable files for the entire session. They were verified at the launch or
    // with the patch, outside of this call.
    void* bundle = choice.path ? engine.loadBundle(choice.path, 0, 0) : engine.loadBundle(path, crc, offset);
    if (choice.path && !bundle && (bundle = engine.loadBundle(path, crc, offset))) attempt("giving up a bundle", [&] {
        fail(choice.source, "the replacement could not be loaded, the game's own bundle is used");
        std::lock_guard lock(mutex);
        if (const auto found = targets.find(choice.source); found != targets.end() && found->second == choice.target) setTarget(choice.source, nullptr);
        choice.target = nullptr;
    });
    if (thread && bundle && cursorRefused) attempt("looking for the cursor", [&] {
        if (!holdsCursor(bundle)) return;
        engine.unload(std::exchange(bundle, nullptr), true);
        std::lock_guard lock(mutex);
        if (!refusedCursors++) journal("the game's cursor was refused: " + utf8(logicalPath(choice.source)));
    });
    if (thread && bundle) attempt("noting a bundle", [&] { remember(bundle, choice); });
    return bundle;
}
void* loadBundleAsync(void* path, uint32_t crc, uint64_t offset) {
    RuntimeThread thread;
    Choice choice;
    if (thread) attempt("choosing a bundle", [&] { choice = choose(path, offset); });
    const auto request = choice.path ? engine.loadBundleAsync(choice.path, 0, 0) : engine.loadBundleAsync(path, crc, offset);
    if (thread && request && !choice.source.empty()) attempt("noting a request", [&] {
        Pending pending{weak(request), choice.source, choice.target};
        std::lock_guard lock(mutex);
        creating.insert_or_assign(request, std::move(pending));
    });
    return request;
}
void* finishedBundle(void* request) {
    const auto bundle = engine.finishedBundle(request);
    RuntimeThread thread;
    if (thread && bundle) attempt("noting a bundle", [&] {
        Choice choice;
        {
            std::lock_guard lock(mutex);
            const auto found = creating.find(request);
            if (found == creating.end()) return;
            choice.source = found->second.source; choice.target = found->second.target;
            creating.erase(found);
        }
        remember(bundle, choice);
    });
    return bundle;
}
void unloadBundle(void* bundle, bool destroyObjects) {
    RuntimeThread thread;
    LoadedRef entry;
    void* owner = nullptr;
    if (thread) attempt("finding a bundle", [&] { if ((entry = findOpen(bundle))) owner = entry->owner ? entry->owner->get() : bundle; });
    engine.unload(bundle, destroyObjects);
    if (entry) attempt("noting a release", [&] {
        // One that Unity did not close is still the game's.
        if (!closed(*entry, bundle, owner)) return;
        std::lock_guard lock(mutex);
        if (const auto found = loaded.find(bundle); found != loaded.end() && found->second == entry) loaded.erase(found);
    });
}
void* loadAsset(void* bundle, void* name, void* type) { return readAsset(engine.loadAsset, bundle, name, type, Reading::Now); }
void* loadAssetAsync(void* bundle, void* name, void* type) { return readAsset(engine.loadAssetAsync, bundle, name, type, Reading::Later); }
void* loadSubAssets(void* bundle, void* name, void* type) { return readAsset(engine.loadSubAssets, bundle, name, type, Reading::Several); }
void* loadSubAssetsAsync(void* bundle, void* name, void* type) { return readAsset(engine.loadSubAssetsAsync, bundle, name, type, Reading::Several); }

// Sets targets and lines up the open bundles that are to follow. `mutex` is held.
static void change(const std::vector<std::pair<std::wstring, TargetRef>>& changes) {
    ++patches;
    lastPatch = {};
    lastPatch.bundles = changes.size(); lastPatch.at = unixTime();
    for (const auto& [source, target] : changes) {
        setTarget(source, target);
        std::erase_if(waiting, [&](const Waiting& item) { return item.source == source; });
        if (const auto open = bySource.find(source); open != bySource.end() && !open->second.expired()) waiting.push_back({source, GetTickCount64()});
    }
    if (!waiting.empty()) bundlesWaiting = true;
    journal("patch: " + std::to_string(changes.size()) + " bundles, " + std::to_string(waiting.size()) + " of them open");
}
void applyPatch(const Manifest& patch) {
    std::vector<std::pair<std::wstring, TargetRef>> changes;
    for (const auto& entry : patch.entries) changes.emplace_back(entry.key, entry.replacement.empty() ? nullptr : std::make_shared<Target>(entry));
    std::lock_guard lock(mutex);
    lastPatchFile = patch.file;
    change(changes);
}
void restoreLaunch() {
    std::lock_guard lock(mutex);
    std::vector<std::pair<std::wstring, TargetRef>> changes;
    for (const auto& [source, target] : launchTargets) if (const auto now = targets.find(source); now == targets.end() || !sameVersion(now->second, target)) changes.emplace_back(source, target);
    for (const auto& [source, target] : targets) if (!launchTargets.contains(source)) changes.emplace_back(source, nullptr);
    lastPatchFile.clear();
    change(changes);
}
void advanceBundles() {
    LARGE_INTEGER frequency, start, now;
    QueryPerformanceFrequency(&frequency);
    QueryPerformanceCounter(&start);
    const auto inTime = [&] { QueryPerformanceCounter(&now); return (now.QuadPart - start.QuadPart) * 1000.0 / frequency.QuadPart < frameBudget; };
    RuntimeThread thread;
    if (!thread) return;
    for (const auto& item : std::vector(watched)) if (const auto entry = item.lock()) attempt("collecting assets", [&] { settle(*entry); });
    {
        std::lock_guard lock(mutex);
        const auto now = GetTickCount64();
        std::erase_if(waiting, [&](const Waiting& item) {
            const auto found = bySource.find(item.source), end = bySource.end();
            const auto entry = found == end ? nullptr : found->second.lock();
            const auto target = targets.find(item.source);
            // Closed meanwhile, or back at the version it has.
            if (!entry || sameVersion(target == targets.end() ? nullptr : target->second, entry->target)) return true;
            // A clip the game holds reads its sound from the bundle when it is played, so that one stays
            // open. It, and what the game never left alone, changes when the game opens it again.
            if (liveSwap && !entry->name.starts_with(L"audio/") && now - item.since <= patience) return false;
            ++lastPatch.loaded; ++lastPatch.left;
            return true;
        });
    }
    // Every bundle first, their assets after the last one: a read would hold up the next swap.
    std::vector<Waiting> held;
    for (bool more = quiet(); more && inTime();) {
        Waiting next;
        LoadedRef entry;
        {
            std::lock_guard lock(mutex);
            if (waiting.empty()) break;
            next = waiting.front();
            waiting.pop_front();
            if (const auto found = bySource.find(next.source); found != bySource.end()) entry = found->second.lock();
        }
        attempt("swapping a bundle", [&] {
            if (!entry || !alive(entry->object->get())) return;
            entry->renewal.reset();
            watch(entry);
            if (!swap(entry, targetOf(entry->source))) { held.push_back(next); return; }
            std::lock_guard lock(mutex);
            ++lastPatch.loaded;
        });
        more = quiet();
    }
    bool swapsLeft;
    {
        std::lock_guard lock(mutex);
        waiting.insert(waiting.end(), held.begin(), held.end());
        swapsLeft = !waiting.empty();
    }
    if (!swapsLeft) for (const auto& item : std::vector(watched)) if (const auto entry = item.lock()) attempt("refreshing a bundle", [&] {
        if (entry->outdated && !entry->renewal) renew(entry);
        while (entry->renewal && inTime() && quiet() && advanceRenewal(entry));
        if (!entry->renewal || GetTickCount64() - entry->since <= patience) return;
        entry->renewal.reset();
        std::lock_guard lock(mutex);
        ++lastPatch.left;
    });
    std::erase_if(watched, [](const auto& item) { const auto entry = item.lock(); return !entry || (entry->requests.empty() && !entry->renewal && !entry->outdated); });
    size_t renewing = 0;
    for (const auto& item : watched) if (const auto entry = item.lock(); entry && (entry->renewal || entry->outdated)) ++renewing;
    std::lock_guard lock(mutex);
    lastPatch.renewing = renewing;
    bundlesWaiting = !waiting.empty() || !watched.empty();
}

void describeBundles(Fields& status) {
    std::lock_guard lock(mutex);
    const auto open = waiting.size() + lastPatch.renewing;
    status.add("lastPatch", lastPatchFile.wstring()).add("mappedBundles", targets.size()).add("patches", patches)
        .raw("patch", Fields().add("bundles", lastPatch.bundles).add("loaded", lastPatch.loaded).add("swapped", lastPatch.swapped).add("failed", lastPatch.failed)
            .add("waiting", open).add("copied", lastPatch.copied).add("replaced", lastPatch.replaced).add("left", lastPatch.left).add("at", lastPatch.at).object())
        .add("changedBundles", lastPatch.bundles).add("refreshRequired", open > 0 || lastPatch.left > 0 || lastPatch.failed > 0)
        .raw("loads", Fields().add("total", totalLoads).add("redirected", redirectedLoads).add("failed", failedLoads).add("outdated", outdatedLoads).object())
        .add("updatedOriginals", updatedOriginals).add("refusedCursor", refusedCursors).add("hookErrors", hookErrors.load());
    std::string list = "[";
    for (const auto& failure : failures) list += (list.size() > 1 ? "," : "") + Fields().add("bundle", failure.bundle).add("reason", failure.reason).object();
    status.raw("failures", list + "]");
}
std::string describeLoaded(bool withAssets) {
    std::lock_guard lock(mutex);
    std::vector<const std::pair<const std::wstring, Seen>*> order;
    for (const auto& item : seen) order.push_back(&item);
    std::sort(order.begin(), order.end(), [](const auto* left, const auto* right) { return left->second.last > right->second.last; });
    std::string list = "[";
    for (const auto* item : order) {
        const auto& [name, entry] = *item;
        Fields row;
        row.add("bundle", name).add("replaced", entry.replaced).add("alive", !entry.loaded.expired())
            .add("first", entry.first).add("last", entry.last).add("loads", entry.loads).add("reads", entry.reads);
        if (withAssets) {
            std::string assets = "[";
            for (auto asset = entry.assets.rbegin(); asset != entry.assets.rend(); ++asset) assets += (assets.size() > 1 ? "," : "") + jsonString(utf8(*asset));
            row.raw("assets", assets + "]");
        }
        list += (list.size() > 1 ? "," : "") + row.object();
    }
    return list + "]";
}
}
