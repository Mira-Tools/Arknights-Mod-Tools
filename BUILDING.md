# Build and verification

Initialize the submodules and update their tracked branches. Windows x64,
Visual Studio C++ build tools, Git LFS, Node.js 24+, and Python 3.12 are required.
Run `git -C vendor/UnityPy lfs pull` to materialize its type-definition data.

Run `node tools/build.cjs --test`. Set `QAQR_PYTHON` to a Python executable if it
is not on PATH. `QAQR_PY_PACKAGES` may point to a prepared directory containing
the packages pinned in `python/requirements.txt`.

The loader and runtime DLL are compiled from `native/` plus the MinHook submodule.
UnityPy is imported unchanged from the QAQ-Revival fork, where the eager
AudioClipConverter import is already excluded. No build-time source patch is
applied. AudioClipConverter, fmod_toolkit and pyfmodex are excluded
from the frozen worker, and the output inventory rejects FMOD and legacy M4A
binaries. Sounds are never encoded: FMOD Vorbis banks are rewrapped as Ogg, PCM banks
as WAV, and everything else is kept as it is.
The frozen worker includes UnityPy modules and type data without shipping a
second source tree. Pillow's AVIF, FreeType and Tk backends, and fsspec with
asyncio, are excluded.

`SpineScale.dll` holds the worker's own kernels, among them a PNG writer
(`native/png.cpp`: filters as libpng chooses them, strips compressed on several
threads) and the checksum of Ogg pages. `python/native.py` finds it. Without a
native build the worker falls back to Pillow and Python. `UnityPyBoost`, the
extension of UnityPy that reads objects, is compiled for the interpreter in
`QAQR_PYTHON` with the static C++ runtime and lies in `build/native`. To run the
Python sources with it, put it beside `vendor/UnityPy/UnityPy/__init__.py`. The build
asks the frozen worker for both with the action `self-check`.

The fork differs from upstream in what starting costs: the generated classes share one
constructor instead of code attrs compiles for each of 891 classes, the common strings
of type trees are a module instead of a parse of the tpk file, equal type trees are read
once, and fsspec is imported only to open a path. Its extension released the members of
every node twice when the class was derived in Python, which crashed CPython 3.12.

The Python packages are open-source libraries with pinned versions; their license
notices are copied into the distribution. The Windows platform and its normal
compiler/runtime components are external platform dependencies.

`dist/component.json` records the dependency commits and hashes of distribution
files. Source changes require rebuilding; do not edit the built runtime manually.
No private credentials, game data or game art belong in this repository.

Each submodule tracks the branch declared in `.gitmodules` and `sources.json`: UnityPy from its organization fork, which carries a change, the others from their upstream repositories.
Use `git submodule update --init --remote --recursive` to select each branch's
latest commit, then rebuild and run verification. The superproject gitlinks and
build manifest record the checkout used for that build; no tag is enforced.

## Runtime boundary

The worker rebuilds separate PC bundles using the current local game bundles as
templates. It preserves the Windows platform and object identities. Textures,
skeletons, atlases, sounds and a short list of visible object values are
replaced (`python/bundle_writer.py`). Every other object stays byte for byte as
it is. Original game files are read only.

Textures are written as the game stores its own: BC7 in the bundle's stream
file, encoded by `native/bc7.cpp` (AVX2; etcpak where that is missing). Pictures
are padded to multiples of four; a model's page with other sides stays RGBA32,
because it is addressed by its sides. New contents take the place of the old
ones in the stream file and unused places become zeros, so no other object has
to change. A result is read back: same objects, untouched objects identical,
stored blocks identical, and a sample of the blocks decoded and compared.

The game draws illustrations as UI pictures, which show only the trimmed
rectangle of the original art. A replaced texture therefore gets its sprite
rewritten (`python/sprites.py`): the whole rectangle, a mesh of four corners and
`downscaleMultiplier` = new width / original width. In Unity 2021.3 that field
scales the coordinates of UI pictures (`Sprite::GetOuterUVs`) and of sprite
meshes (`RecalculateUVs`), so a texture may have any size while rectangle,
pivot and pixels per unit stay. Some textures have a margin of up to three
pixels around the rectangle. A picture with the shape of the texture keeps it;
any other is taken for the art alone and starts in the corner.

A skeleton takes the form of the asset it replaces. The game reads an asset
named `*.skel` as binary whatever it holds, so a JSON skeleton is written in
binary (`python/spine_binary.py`). Every skeleton is read to its end before it is
written, once for its content, and an atlas must not have more pages than the
game has textures for.

Sounds go into the stream file of their clip as they are: the player asks FMOD
for an FSB5 bank first and for any format it knows second. Plain 16 bit WAV
becomes an uncompressed FSB5 bank. A voice made for a language that is not
installed replaces the same lines of the installed ones.

PC discovery overlays `PersistentData/Bundles` on `StreamingAssets/AB/Windows`
by complete relative path, unless the downloads' `hot_update_list.json` is older
than the installed one: after a game update the game replaces them instead of
loading them. A root's list names its current files. Bundles are identified by
logical path, without the content tag the game adds to most file names since
26-11-22 (`avatar_hub.ac3494.ab` is `avatar_hub.ab`).
Wrapped paths and operator lookups use these lists first. Only roots without
a list need directory discovery. A new download with a different distribution
hash can reuse the installed file when both lists give the same nonempty MD5
and positive unpacked size. Files downloaded before names had a content tag keep
their old name; `persistent_res_list.json` names them, and they count while
their MD5 is the listed one. Missing manifest downloads are retried without
using another version's asset map.

The game's resource manifest (the `.idx` its list names: a FlatBuffer after a
128-byte signature) gives the asset paths each bundle holds, the same paths as
the bundle's own containers, which do not change when a bundle is renamed or
repacked. Builds record them per bundle in `bundle-index.json` (`assets`), and
conversions write them to `.qaqr-resources.json` (`bundleAssets`). When a Mod's
bundle is gone, those paths, or a manifest the game kept from before the update,
lead to the one bundle that now holds them. That bundle is then also read as the
former one: only the objects those assets load, named after the former bundle,
so Mod files keep their names. Only missing bundles need an owner search.
An asset shared by multiple bundles or a set split between bundles cannot
establish a unique destination. Discovery covers `chararts`, `skinpack`, `charpack`,
`arts/dynchars` (including outfit suffixes), and operator texture dependencies.
Dynamic portraits, entrances, special illustrations and multiple atlas pages
follow their actual prefab, skeleton and material references. Same-named assets
are distinguished by references, never by their iteration order.

`python/worker.py` runs one request from stdin, or with `--serve` one per line until
stdin closes (`python/serve.py`). Every action is answered in both ways. A resident
worker empties its caches of the game when the lists on disk or the version named in a
request change. Errors carry the kind of exception and the place it was raised; the
whole trace goes to stderr.

`convert` (`python/convert.py`) takes a Mod apart in one pass. Each raw bundle becomes a
folder of its own with the resources it changes and `.qaqr-resources.json`. Bundles are
recognised by content and know their logical path (`m_Name` of the AssetBundle), so the
file may be renamed. Objects are bound by path id, which is the same on Android and PC,
and by name where there is none. Pictures are compared as pixels with the Android
original (a digest index) and the PC original. One that only went through another
compression counts as unchanged when something else in the same bundle was really
changed; block means must stay within the limits measured on 504 unmodified pairs.
Loose files are bound by name; JPG, WebP, BMP, TGA, DDS, ASTC and KTX pictures become
PNG, recordings find their voice bundle by folder or `mod.ini`, and `.emip` packages
are applied to the game's bundle first. A request without an action is the form with a
plan: one answer describes, a second request writes what was chosen.

`export` writes a part of the game or a version of a Mod as a folder an author can work
on, bound so that it imports as it is. `check-skeletons` lists the animations, events,
bones and lengths in which a Mod's skeletons differ from the game's. Previews
(`python/preview.py`, `preview_files.py`) hand out skeletons, atlases and BC7 or RGBA32
textures as they are stored; they never enlarge. `texture-rows` names the enlarged page
of the store that belongs to a picture, with the code a build uses.

Conversion accepts `selectedIds` from its analysis report. Whole bundles require
an explicit selection; identical/different comparisons describe the current PC
baseline and do not prove which changes were authored in an old mobile bundle.
Copies include `.qaqr-resources.json`, binding each resource to a logical bundle
and target name, and to the object's path id, which is the same on Android and
PC. Preserve this file when moving a converted Mod.

A build is asked for with the files of the library itself (`mods`: id, folder,
resources with their bindings, in build order). No copy of them is needed: each
file is hashed under a handle that keeps writers out, and what a bundle is made
from must have that hash, or the build stops with the code `inputChanged`.
Preparation combines all enabled resource edits for each original bundle, checks
for edits to the same object, and verifies all unselected objects remain
unchanged. With `skipUnboundMods` it leaves out every Mod that has a resource
without exactly one place in the current game or a file that cannot be used,
reports it in `skippedMods` with a code for the reason (`python/errors.py`), and
builds the others; a Mod is never applied in part, with one exception. UnityPy
reads a bundle that is cut off or overwritten without a word, so an original is
compared with the MD5 of the game's own list before it is used. A damaged one
stays as it is, its Mods are listed, and their other bundles are built.
`excludeMods` leaves Mods out from the start. `dryRun` plans a full build
without an output and returns `skippedMods` and the game's `gameVersion`. The
names of an original's objects are remembered by its content in
`bundle-names.json`, so each original is read for them once.

Enlarged pages come from `Runtime/Textures`, keyed by the source, its size, the
model and the encoder (`python/hd.py`). A build never computes one. It takes what
is there, writes the plain picture for the rest and lists them in
`missingTextures`; the request `enhance` makes them with ArkUpscale, and the next
build takes them up. Pictures that stay the same are then copied from the earlier
bundle, which its index entry describes (`pictures`), without being opened or
compressed again. A bundle that leaves a build is kept in `Runtime/Variants`
under a key of everything it was made from, so switching back takes it over.
Both stores have a size limit.

Tests build real bundles with made-up content (`tests/unity_fixture.py`).

`ArkLoader --check --manifest <manifest.tsv>` verifies paths and both original and
replacement SHA-256 values without starting the game. Add `--changed-only` to
reuse verified file identities, sizes, timestamps and file journal sequence numbers.
A sequence number of 0 belongs to a file without a change since the volume has a
change journal, and counts while there is one. Files without a usable journal
record are hashed on every check. `native/validation.cpp` and `python/file_hashes.py`
write the same text for a file and read each other's records.
`--launch` uses the same cache; a changed file is hashed again. The injected DLL
does not repeat the launcher's verification while Unity is starting.
`--launch` is a separate,
explicit operation. It starts the selected executable and loads the supplied
runtime DLL through the normal Windows process APIs. It does not alter protection
services, patch the game executable, or fall back to another injector. Its options
are `--resizable-window`, `--coalesce-mouse`, `--system-cursor` (the game does not get
its cursor pictures; no file is touched), `--screen-refresh` and `--background-fps <5-120>` (a lower frame
rate while another window is in front, never a higher one).

The runtime resolves documented Unity AssetBundle file-loading interfaces through
exported IL2CPP APIs and redirects only exact manifest paths. Packed offsets and
memory-based loading are unsupported; the game uses neither for its bundles. A
replacement that cannot be loaded gives way to the game's own bundle. Missing
interfaces disable the runtime and produce a status report. A call the game was
built without is left unpatched. The runtime also exposes a local, PID-checked
endpoint for one request at a time. `ArkLoader --reload --manifest <patch.tsv> --pid <pid>`
accepts only partial manifests under the running session's `PC-Bundles/reloads` tree.
Only affected bundles are rebuilt, including other enabled edits sharing those
bundles. Every build takes over finished bundles whose output key matches: the
original, the content and target of each input, approved conflicts and the choice
of quality. File and Mod names are not part of it. The hash of a bundle is
verified before reuse. Raise the `incremental-bundle-build-vN` capability and
`GENERATION` together when the same inputs must produce a different bundle.
A build of the library works in its directory and lists each finished bundle in
`bundle-index.partial.jsonl`, so one that was stopped is continued by the next.
Manifests and reload indexes support up to 65536 bundles.

A patch is acknowledged when its files are verified. Files verified for the launch or
with an earlier patch of the session are not read again. `--launch-state` drops all
patches without reading anything. The game's main thread applies a patch at the start of
the next frames, a few milliseconds in each: every open bundle of the patch is unloaded
with `Unload(false)`, loaded in its new version and put behind the managed wrapper the
game already holds. The game goes on using that wrapper and releases it as always, so no
bundle stays open that the game does not know. A later patch wins over one that is still
waiting.

Bundles are swapped only while the engine loads nothing and has nothing queued
(`Application.isLoadingLevel`). Closing a bundle that is being read makes Unity finish
everything in its queue on the spot, and a read of another bundle that leads into the
closed one loses what it has not reached. A bundle that finds no such moment within 20
seconds keeps its version until the game opens it again. So do bundles with sounds, whose
clips read from the open bundle when they are played, and with `QAQR_ARKNIGHTS_LIVE_SWAP=0`
in the loader's environment all bundles.

Objects on screen survive the change. `--screen-refresh` also brings them up to date; it
is off until it has been tried in the game. A rebuilt bundle has the object graph of the
original, so the assets the game has read are read again from the new bundle, one after
the other, and compared side by side. A texture of the same name, size, format and mip
count is copied over the one on screen. One of another size, or whose sprite shows another
part of it, takes its place in materials, sprites, `Image` and `RawImage`. Pages of a
Spine model change only when its skeleton and atlas have the same bytes, which the runtime
compares itself. Replacing a skeleton would restart an animation the game drives its
battle events with, so such a model changes when its view is entered again; so do objects
reached through another bundle. Whatever is missing, was destroyed meanwhile or does not
match stays as it is, and a comparison that grows too large changes nothing. The status
counts what still shows an earlier version.

`--runtime-status` answers with the state, version, results of the last patch,
failures, memory and whether the game has updated itself since its start; without a
runtime it fails with the code `NO_RUNTIME` and the last state written down.
`--loaded [--assets]` lists the last 512 bundles the game opened by their logical
names. State (`runtime-status.json`) and log (`runtime.log`, `runtime.previous.log`)
lie beside `PC-Bundles`, which only administrators can open. The log names every replaced
bundle just before it is opened; its last line survives a crash of the game. A game build missing the
reload interfaces retains ordinary file redirection and reports reload as
unsupported. No game compatibility or visual validation is implied by a reload
acknowledgement.

Compilation, manifest tests and round-trip bundle checks do not establish game
compatibility. The current implementation is experimental until exercised in the
target game. `gameRuntimeValidated` remains false in generated component metadata.
