// Exercises the runtime's routing, its work in a frame and the real local pipe on the stand-in of
// fake_unity.hpp. This is deliberately not evidence of actual game compatibility.
#include "../native/runtime.cpp"
#include "fake_unity.hpp"
#include <iostream>
#include <thread>
#include <utility>

namespace {
void check(bool condition, const char* text) { if (!condition) throw std::runtime_error(text); }
fs::path root, patches;
int calls = 0;

// A bundle file with what the stand-in finds in it.
fs::path bundleFile(const fs::path& file, const fake::Content& content) {
    fs::create_directories(file.parent_path());
    std::ofstream(file) << utf8(content.identity) << content.art << content.artSize << content.body << content.skeleton;
    fake::files[normalized(file)] = content;
    return file;
}
fs::path original(const wchar_t* name) { return bundleFile(executable.parent_path() / L"Arknights_Data/StreamingAssets/AB/Windows" / name, {name}); }
fs::path patch(const std::wstring& id, const fs::path& source, const fake::Content* content, bool corrupt = false) {
    const auto folder = patches / id;
    fs::create_directories(folder);
    const auto place = utf8(fs::relative(source, executable.parent_path()).generic_wstring());
    std::ofstream stream(folder / L"manifest.tsv", std::ios::binary);
    stream << "QAQR-ARKNIGHTS-PATCH\t1\nGAME\t" << utf8(executable.wstring()) << '\n';
    if (!content) stream << "REMOVE\t" << place << '\t' << sha256(source) << '\n';
    else {
        const auto replacement = bundleFile(folder / L"changed.ab", *content);
        stream << "BUNDLE\t" << place << "\tchanged.ab\t" << sha256(source) << '\t' << (corrupt ? std::string(64, '0') : sha256(replacement)) << '\n';
    }
    return folder / L"manifest.tsv";
}
std::string send(const std::wstring& request) { return runtimeRequest(GetCurrentProcessId(), request); }
bool has(const std::string& answer, const char* part) { return answer.find(part) != std::string::npos; }
// One frame of the game, entered as Unity enters its scripts.
void nextFrame() { ++fake::frames; invokeManaged(&fake::update, nullptr, nullptr, nullptr); }
// The frames a patch needs, however slow this computer is.
void settleFrames() { for (int i = 0; i < 200 && bundlesWaiting; ++i) nextFrame(); check(!bundlesWaiting, "A patch never ended"); }
void apply(const fs::path& file) { check(has(send(file.wstring()), "\"success\":true"), "Scoped patch rejected"); settleFrames(); }
void restore() { check(has(send(L"?launch"), "\"success\":true"), "The state of the launch was refused"); settleFrames(); }
void* open(const fs::path& file) { auto path = new std::wstring(file.wstring()); return loadBundle(path, 7, 0); }
fake::Prefab* show(void* bundle) { return static_cast<fake::Prefab*>(loadAsset(bundle, new std::wstring(L"dyn/prefab"), &fake::gameObject)); }
int shownArt(const fake::Prefab* page) { return static_cast<fake::Sprite*>(page->picture->shown)->picture->native->pixels; }

void startsWithUnity() {
    runtimeDomain = nullptr;
    const auto realInitializer = managedInitializer;
    static bool ready = false;
    managedInitializer = [] { ++calls; if (!ready) throw BindingsNotReady("Bindings not registered yet"); enterManagedRuntime(); };
    std::thread([] { enterManagedRuntime(); }).join();
    ++initializationDepth;
    enterManagedRuntime();
    --initializationDepth;
    check(calls == 0, "Setup ran on a native thread or before Unity's initialization returned");
    enterManagedRuntime();
    check(initializationState == 0 && calls == 1, "Early Unity bindings were treated as a permanent failure");
    ready = true; nextInitializationAttempt = 0;
    enterManagedRuntime(); enterManagedRuntime();
    check(initializationState == 2 && calls == 2, "Managed startup was repeated or re-entered");
    managedInitializer = realInitializer;
}
void followsPatches(const fs::path& a) {
    setPatching(true, true);
    auto bundle = open(a);
    auto page = show(bundle);
    const auto wrapper = bundle;
    fake::Content first{L"a.ab", 1};
    first.body = 11;
    send(patch(L"first", a, &first));
    check(fake::behind(bundle)->content.art == 0, "The patch was applied off the main thread");
    std::thread([&] { invokeManaged(&fake::update, nullptr, nullptr, nullptr); }).join();
    invokeManaged(&fake::other, nullptr, nullptr, nullptr);
    check(fake::behind(bundle)->content.art == 0, "The patch was applied outside of a frame's script calls");
    settleFrames();
    check(bundle == wrapper && fake::behind(bundle)->open && fake::behind(bundle)->content.art == 1, "An open bundle did not follow its patch");
    check(shownArt(page) == 1 && page->body->native->pixels == 11, "Pictures on screen did not follow the patch");
    check(has(send(L""), "\"waiting\":0,\"copied\":2,\"replaced\":0,\"left\":0") && has(send(L""), "\"refreshRequired\":false"), "The refresh was not reported");

    // The game releases what it holds, and opens it again: nothing may still be open.
    unloadBundle(bundle, true);
    check(fake::opened.empty() && !fake::behind(bundle), "Releasing the game's bundle left the patched one open");
    bundle = open(a);
    check(bundle && fake::behind(bundle)->content.art == 1, "A page opened after a patch and a release got no bundle");

    // Another skeleton: the model keeps its pages, everything else changes.
    page = show(bundle);
    fake::Content second{L"a.ab", 2};
    second.body = 22; second.skeleton = "other bones";
    apply(patch(L"second", a, &second));
    check(shownArt(page) == 2 && page->body->native->pixels == 11, "A model got the pages of another skeleton");
    check(has(send(L""), "\"refreshRequired\":true"), "A model left as it was is not reported");

    // Another size: the picture is replaced where it is shown, and still follows the next patch.
    fake::Content third{L"a.ab", 3, 1024};
    apply(patch(L"third", a, &third));
    check(shownArt(page) == 3 && page->art->native->pixels == 2, "A picture of another size was copied over the shown one");
    fake::Content fourth{L"a.ab", 4, 1024};
    apply(patch(L"fourth", a, &fourth));
    check(shownArt(page) == 4, "A replaced picture did not follow the next patch");
    // The same size, but the sprite shows another part of it: the sprite has to change too.
    fake::Content whole{L"a.ab", 5, 1024};
    whole.outline = 1;
    apply(patch(L"whole", a, &whole));
    check(shownArt(page) == 5 && static_cast<fake::Sprite*>(page->picture->shown)->outline == 1, "A picture was cut to the outline of the one before");

    // More than can be compared: nothing changes on screen, and that is said.
    fake::Content deep{L"a.ab", 6, 1024};
    deep.depth = 400; deep.outline = 1; deep.body = 66; deep.skeleton = "six";
    apply(patch(L"deep", a, &deep));
    const auto deeper = show(bundle);
    deep.art = 7; deep.body = 77; deep.skeleton = "seven";
    apply(patch(L"deeper", a, &deep));
    check(shownArt(deeper) == 6 && deeper->body->native->pixels == 66 && !has(send(L""), "\"left\":0"), "A comparison that was cut short still changed the screen");

    // Two patches before a frame: only the last one is opened.
    unloadBundle(bundle, true);
    bundle = open(a);
    page = show(bundle);
    const auto before = fake::openings;
    send(patch(L"fifth", a, &first)); send(patch(L"sixth", a, &second));
    settleFrames();
    check(fake::openings == before + 1 && fake::behind(bundle)->content.art == 2, "A patch that was overtaken was still applied");

    // Without one of Unity's calls the bundle still changes, and what is on screen stays.
    unloadBundle(bundle, true);
    bundle = open(a);
    page = show(bundle);
    const auto copy = std::exchange(engine.copyTexture, nullptr);
    apply(patches / L"first/manifest.tsv");
    engine.copyTexture = copy;
    check(fake::behind(bundle)->content.art == 1 && shownArt(page) == 2 && has(send(L""), "\"left\":1"), "A missing call was not taken as a picture left alone");
    apply(patch(L"remove", a, nullptr));
    check(fake::behind(bundle)->content.art == 0, "Disabling did not restore the original bundle");
    unloadBundle(bundle, true);
}
// Neither the game's loading nor its scripts may be disturbed by a swap.
void waitsForTheGame(const fs::path& a, const fs::path& b) {
    fake::Content first{L"a.ab", 1}, second{L"a.ab", 2};
    auto bundle = open(a);
    const auto other = open(b);
    auto page = show(bundle);
    const auto reading = static_cast<fake::Request*>(loadAssetAsync(other, new std::wstring(L"dyn/prefab"), &fake::gameObject));
    fake::loading = true;
    send(patch(L"waits", a, &first));
    for (int i = 0; i < 300; ++i) nextFrame();
    check(fake::behind(bundle)->content.art == 0 && has(send(L""), "\"waiting\":1"), "A bundle was closed while the game was loading");
    reading->done = true; fake::loading = false;
    settleFrames();
    check(fake::behind(bundle)->content.art == 1 && shownArt(page) == 1, "A patch that had to wait was lost");

    // Loading that does not end is not cut short: the next opening gets the new version.
    setPatching(true, true, 30);
    fake::loading = true;
    send(patch(L"late", a, &second));
    Sleep(60);
    settleFrames();
    fake::loading = false;
    nextFrame();
    check(fake::behind(bundle)->content.art == 1 && has(send(L""), "\"swapped\":0") && has(send(L""), "\"left\":1"), "A swap was forced, or the bundle left behind is not reported");
    setPatching(true, true);
    unloadBundle(bundle, true);
    bundle = open(a);
    check(fake::behind(bundle)->content.art == 2, "The next opening did not get the new version");
    page = show(bundle);

    // A bundle that cannot be closed stays with the game, and is tried again.
    fake::refusedCloses = 1;
    send(patches / L"waits/manifest.tsv");
    nextFrame();
    check(fake::behind(bundle) && fake::behind(bundle)->open && fake::behind(bundle)->content.art == 2, "A bundle that stayed open was taken from the game");
    settleFrames();
    check(fake::behind(bundle)->content.art == 1, "A bundle that could not be closed was given up");
    // Scripts that run inside of the closing release this very bundle.
    static void* released;
    released = bundle;
    fake::whileClosing = [] { unloadBundle(released, true); };
    apply(patches / L"late/manifest.tsv");
    check(fake::opened.size() == 1 && !fake::behind(bundle), "A bundle was opened for a wrapper the game had released");
    bundle = open(a);
    check(bundle && fake::behind(bundle)->content.art == 2, "The page got no bundle after its release inside of a swap");

    // The game drops unused objects between the reading and the refresh.
    page = show(bundle);
    fake::afterReading = [] { fake::loading = true; };
    send(patches / L"waits/manifest.tsv");
    nextFrame();
    fake::afterReading = nullptr;
    const auto fresh = fake::behind(bundle)->prefab;
    check(fresh && shownArt(page) == 2, "The refresh did not wait for the game");
    fake::destroy(fresh);
    fake::loading = false;
    settleFrames();
    check(shownArt(page) == 2 && page->picture->shown->native && !has(send(L""), "\"left\":0"), "Objects the game had destroyed were put on screen, or are not reported");
    unloadBundle(bundle, true);
    unloadBundle(other, true);
}
// At the end of the game Unity destroys every bundle, and only then lets the scripts release theirs.
void endsWithSwappedBundles(const fs::path& a) {
    const auto bundle = open(a);
    const auto before = fake::behind(bundle)->content.art;
    apply(patches / (before == 2 ? L"waits/manifest.tsv" : L"late/manifest.tsv"));
    const auto native = fake::behind(bundle);
    check(native->content.art != before && native->wrapper != bundle, "The bundle was not swapped");
    native->open = false;
    fake::opened.erase(native->content.identity);
    native->wrapper->native = nullptr;
    const auto refused = [&](const auto& use) { try { use(); } catch (const std::runtime_error&) { return !fake::behind(bundle); } return false; };
    check(refused([&] { show(bundle); }), "An asset was read from a bundle Unity had destroyed");
    check(refused([&] { unloadBundle(bundle, true); }), "A bundle Unity had destroyed was released again");
    apply(patches / (before == 2 ? L"late/manifest.tsv" : L"waits/manifest.tsv"));
}
// The two switches, and bundles that never change while they are open.
void leavesTheScreen(const fs::path& a, const fs::path& sound) {
    fake::Content first{L"a.ab", 1}, second{L"a.ab", 2}, clip{L"sound", 1};
    setPatching(true, false);
    auto bundle = open(a);
    const auto page = show(bundle);
    apply(patch(L"unseen", a, &second));
    check(fake::behind(bundle)->content.art == 2 && shownArt(page) == 1 && has(send(L""), "\"copied\":0,\"replaced\":0,\"left\":1") && has(send(L""), "\"refreshRequired\":true"),
        "Without the refresh the screen changed, or the old picture is not reported");
    setPatching(false, false);
    apply(patch(L"later", a, &first));
    check(fake::behind(bundle)->content.art == 2 && has(send(L""), "\"left\":1"), "A bundle followed a patch with the swap switched off");
    unloadBundle(bundle, true);
    bundle = open(a);
    check(fake::behind(bundle)->content.art == 1, "The next opening did not get the new version");
    unloadBundle(bundle, true);
    setPatching(true, true);
    const auto music = open(sound);
    apply(patch(L"clip", sound, &clip));
    check(fake::behind(music)->content.art == 0 && has(send(L""), "\"left\":1"), "A bundle with sounds changed under its clips");
    restore();
    check(has(send(L""), "\"left\":0"), "A bundle that has the version of the launch counts as left behind");
    unloadBundle(music, true);
}
// Back to the launch: one bundle had a target there, the others had none.
void returnsToLaunch(const fs::path& a, const fs::path& c) {
    const auto bundle = open(c);
    check(fake::behind(bundle)->content.art == 3, "The launch's bundle was not used");
    apply(patch(L"pause", c, nullptr));
    check(fake::behind(bundle)->content.art == 0, "The launch's bundle was not taken away");
    // Its file is not read again: it could not be, with another content.
    std::ofstream(manifestFile.parent_path() / L"launch.ab") << "changed since";
    restore();
    const auto answer = send(L"");
    check(fake::behind(bundle)->content.art == 3 && has(answer, "\"lastPatch\":\"\"") && has(answer, "\"mappedBundles\":1"), "The state of the launch did not come back");
    unloadBundle(bundle, true);
    const auto plain = open(a);
    check(fake::behind(plain)->content.art == 0 && has(send(L""), "\"outdated\":0"), "A Mod that was switched off counts as lost to an update");
    unloadBundle(plain, true);
}
void fallsBack(const fs::path& b) {
    auto bundle = open(b);
    const auto broken = patch(L"broken", b, new fake::Content{L"b.ab", 5});
    fake::files.erase(normalized(patches / L"broken/changed.ab"));
    apply(broken);
    check(fake::behind(bundle)->open && fake::behind(bundle)->content.art == 0, "A bundle was lost with its patch");
    check(has(send(L""), "\"failures\":[{\"bundle\":\"b.ab\""), "The failed patch is not reported");
    unloadBundle(bundle, true);
    send(broken);
    bundle = open(b);
    check(bundle && fake::behind(bundle)->content.art == 0, "The game got nothing instead of its own bundle");
    unloadBundle(bundle, true);
    // An error of ours, or a managed exception, ends at the hook.
    fake::refuseStrings = true;
    send(patch(L"seventh", b, new fake::Content{L"b.ab", 7}));
    bundle = open(b);
    fake::refuseStrings = false;
    check(bundle && has(send(L""), "\"hookErrors\":1"), "An error inside a hook reached the game");
    unloadBundle(bundle, true);
    // The game updates itself while it runs.
    check(has(send(L""), "\"gameUpdated\":false"), "An update was reported without one");
    std::ofstream(executable.parent_path() / L"Arknights_Data/StreamingAssets/AB/Windows/hot_update_list.json") << "{}";
    check(has(send(L""), "\"gameUpdated\":true"), "An update of the game was not noticed");
    std::ofstream(b) << "a longer original";
    bundle = open(b);
    check(fake::behind(bundle)->content.art == 0 && has(send(L""), "\"updatedOriginals\":1") && has(send(L""), "\"outdated\":1"), "A bundle made for the earlier original was given to the updated game");
    unloadBundle(bundle, true);
}
void answers(const fs::path& a) {
    check(!has(send(patch(L"invalid", a, new fake::Content{L"a.ab", 9}, true)), "\"success\":true"), "Corrupt patch accepted");
    check(!has(send((root / L"outside.tsv").wstring()), "\"success\":true"), "Out-of-scope patch accepted");
    for (int i = 0; i < 600; ++i) {
        const auto file = original((L"many/" + std::to_wstring(i) + std::wstring(100, L'x') + L".0a1b2c.ab").c_str());
        const auto bundle = open(file);
        show(bundle);
        if (i < 599) unloadBundle(bundle, true);
    }
    const auto list = send(L"?loaded assets");
    check(list.size() > 65536 && list.ends_with("]}"), "A long answer was cut");
    check(has(list, ("\"bundles\":[{\"bundle\":\"many/599" + std::string(100, 'x') + ".ab\",\"replaced\":false,\"alive\":true").c_str()) && has(list, "\"assets\":[\"dyn/prefab\"]"), "The last bundle does not lead the list");
    check(has(list, "\"alive\":false") && !has(list, "many/0xxx"), "The list of loaded bundles is not bounded");
    const auto file = root / L"runtime-status.json";
    std::ifstream status(file); std::string state((std::istreambuf_iterator<char>(status)), {});
    check(has(state, "\"state\":\"active\""), "The state is not beside the bundles' folder");
    std::ifstream log(root / L"runtime.log"); std::string lines((std::istreambuf_iterator<char>(log)), {});
    check(has(lines, " loaded: a.ab\n") && !has(lines, "loaded: many/"), "The log does not name the replaced bundles the game opened");
}
void keepsComfort(const fs::path& a) {
    fake::Content content{L"cursor.bin", 1};
    content.cursor = true;
    const auto cursor = bundleFile(a.parent_path() / L"anon/cursor.bin", content);
    auto bundle = open(cursor);
    check(bundle && loadAsset(bundle, new std::wstring(L"pc_mouse_mgr"), &fake::gameObject), "The cursor was refused without being asked to");
    unloadBundle(bundle, true);
    refuseCursor(true);
    check(!open(cursor) && !open(cursor) && fake::opened.empty(), "The bundle with the cursor was given to the game or left open");
    check(has(send(L""), "\"refusedCursor\":2"), "The refusals are not in the status");
    // Known by its own name as well as by what it holds.
    const auto name = std::exchange(engine.name, nullptr);
    check(!open(cursor), "The bundle with the cursor is not known by its contents");
    engine.name = name;
    const auto holds = std::exchange(engine.contains, nullptr);
    check(!open(cursor) && fake::opened.empty(), "The bundle with the cursor is not known by its name");
    engine.contains = holds;
    bundle = open(a);
    check(show(bundle), "More than the cursor was refused");
    unloadBundle(bundle, true);
    // An engine that answers in another way than expected must not cost the game its bundles.
    for (const auto answer : {static_cast<bool (*)(void*, void*)>(nullptr), static_cast<bool (*)(void*, void*)>([](void*, void*) { return true; })}) {
        const auto contains = std::exchange(engine.contains, answer);
        bundle = open(a);
        engine.contains = contains;
        check(show(bundle), "A bundle was refused on an answer that means nothing");
        unloadBundle(bundle, true);
    }
    refuseCursor(false);

    BackgroundRate rate;
    rate.step(false); rate.step(false);
    check(fake::rate == 120, "The rate changed without a limit");
    rate.setLimit(30);
    rate.step(false);
    check(fake::rate == 120 && fake::sync == 1, "A passing window lowered the rate");
    rate.step(false);
    check(fake::rate == 30 && fake::sync == 0 && rate.active(), "The rate stayed up in the background");
    fake::rate = 60;  // The game enters another mode.
    rate.step(false);
    check(fake::rate == 30, "The game's own choice raised the rate in the background");
    rate.step(true);
    check(fake::rate == 60 && fake::sync == 1 && !rate.active(), "The game did not get its rate back");
    fake::rate = 24; fake::sync = 0;
    rate.step(false); rate.step(false);
    check(fake::rate == 24, "The limit raised the rate");
}
}
int wmain(int argc, wchar_t** argv) {
    try {
        check(argc == 2, "Supply a new isolated test directory");
        root = fs::absolute(argv[1]); check(!fs::exists(root), "Test directory already exists");
        executable = root / L"game/Arknights.exe"; manifestFile = root / L"output/manifest.tsv"; patches = root / L"output/reloads";
        fs::create_directories(executable.parent_path()); fs::create_directories(patches);
        std::ofstream(executable) << "synthetic fixture, never executed";
        const auto a = original(L"a.0fb6d9.ab"), b = original(L"b.ab"), c = original(L"c.ab"), sound = original(L"audio/sound.ab");
        fake::files[normalized(sound)].identity = L"sound";
        const auto launched = bundleFile(manifestFile.parent_path() / L"launch.ab", {L"c.ab", 3});
        fake::files[normalized(a)].identity = L"a.ab";
        fake::install();
        fake::registered = true;
        startsWithUnity();
        std::ofstream(manifestFile, std::ios::binary) << "QAQR-ARKNIGHTS-BUNDLES\t1\nGAME\t" << utf8(executable.wstring())
            << "\nBUNDLE\t" << utf8(fs::relative(c, executable.parent_path()).generic_wstring()) << "\tlaunch.ab\t" << sha256(c) << '\t' << sha256(launched) << '\n';
        useManifest(readManifest(manifestFile));
        prepareTargets();
        openJournal(root);
        memoryRead = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        updateWatch.start();
        canSwap = true;
        setState("active", "test");
        std::thread([] { reloadServer(nullptr); }).detach();
        for (int i = 0; i < 100 && !WaitNamedPipeW(pipeName(GetCurrentProcessId()).c_str(), 20); ++i) Sleep(10);

        followsPatches(a);
        waitsForTheGame(a, b);
        endsWithSwappedBundles(a);
        leavesTheScreen(a, sound);
        returnsToLaunch(a, c);
        fallsBack(b);
        keepsComfort(a);
        answers(a);

        const auto bundle = open(a);
        std::exception_ptr workerError;
        std::thread([&] { try { check(!fake::registered && show(bundle) && !fake::registered, "A foreign thread was not registered for its call only"); } catch (...) { workerError = std::current_exception(); } }).join();
        if (workerError) std::rethrow_exception(workerError);
        check(!fake::strangers && fake::attached > 0 && fake::attached == fake::detached && fake::registered, "Threads were not registered, or stayed registered");
        originalShutdown = [] { fake::registered = false; };
        shutdownRuntime();
        check(detaching && !RuntimeThread(), "Runtime shutdown did not precede domain teardown");
        std::cout << "Runtime: start with Unity, redirection, patches in a frame, refresh, fallbacks, answers and shutdown verified on a stand-in; no game executed.\n" << std::flush;
        ExitProcess(0);
    } catch (const std::exception& error) { std::cerr << error.what() << '\n' << std::flush; ExitProcess(1); }
}
