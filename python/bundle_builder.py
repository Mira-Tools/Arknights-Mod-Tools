"""Plans which bundles the enabled Mods need, takes over those that exist and builds the others.

The game folder is only read. A request names the files of the library, what each is bound to and the
Mod it belongs to. Files are read where they are: what a bundle is made from has the hash it was
planned with, or the build stops with the code `inputChanged`."""
import hashlib
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path, PurePosixPath

import audio
import hd
import kernels
from errors import DAMAGE, BadInput, Failure, GameFileDamaged, answer, reading
from file_hashes import FileHashes, write_bundle
from names_index import NamesIndex, healthy
from pc_layout import (CHARACTER, bundle_assets, character_hints, checked_file, current_bundles, earlier_bundle_assets, game_roots, game_version, listed_md5, logical_path,
                       relative_path, relocations, requested_bundles)
from quality import bundle_quality, page_enabled
from texture_pairs import companions, stock_effect
from texture_store import LIMIT as TEXTURE_LIMIT, TextureStore
from variants import LIMIT as VARIANT_LIMIT, Variants, link, readable
from worker import normalized

# The same inputs give another bundle: raise it with the incremental-bundle-build-vN capability.
# Version 10 only makes the bundles anew that `variants.readable` refuses, so all others stay.
GENERATION = 9
MAX_BUNDLES = 65536
PARTIAL_INDEX = 'bundle-index.partial.jsonl'
OBJECTS = '.objects.json'


def report(phase, done, total):
    """One line per bundle on stderr: the caller only stops a build that falls silent."""
    try:
        sys.stderr.write('\t'.join(('QAQR-PROGRESS', phase, str(done), str(total))) + '\n')
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass  # The caller is gone. Finish anyway: the next build takes these bundles over.


def unhindered(action):
    """Replace or remove a file that a reader may hold for a moment: the manager's check
    of the library, which only reads, or a scanner."""
    for attempt in range(8):
        try:
            return action()
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


def place(target, write=None, *, bundle=None):
    """A file appears under its name complete, or not at all."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.new')
    temporary.unlink(missing_ok=True)

    def publish():
        unhindered(lambda: os.replace(temporary, target))
    if bundle is not None:
        return write_bundle(temporary, bundle, publish)
    write(temporary)
    publish()


# A library build makes each bundle on its own, so several are made at once, each in a process of
# its own: parsing and writing a bundle is Python work that one process does on one core. A patch
# for the running game, of a few bundles, is made in the worker itself, which saves the start-up.
PARALLEL_FROM = 8


def build_workers(request, count):
    wanted = request.get('buildWorkers')
    if isinstance(wanted, int) and wanted >= 1:
        return min(wanted, count, 16)
    if count < PARALLEL_FROM:
        return 1
    # Half the logical processors leaves the machine responsive; each process holds one bundle.
    return max(1, min(count, (os.cpu_count() or 2) // 2, 8))


def _child_started():
    # The worker's stdout carries its answer to the manager and nothing else.
    sys.stdout = sys.stderr

    # The manager ends a build by ending the worker. Its processes would wait for work for ever,
    # and finish bundles in a folder the next build is working in.
    def leave():
        multiprocessing.parent_process().join()
        os._exit(1)
    threading.Thread(target=leave, daemon=True).start()


class Pool:
    """The processes a build shares between reading the originals and making the bundles,
    started when the first batch large enough for them comes."""
    def __init__(self, request):
        self.request, self.executor = request, None

    def run(self, function, tasks, progress=None):
        """Results in the order of the tasks. `progress(done, index, result)` hears of each as it
        comes, in the order they finish. The first error stops the rest."""
        workers = build_workers(self.request, len(tasks))
        results = [None] * len(tasks)
        if workers == 1:
            for index, task in enumerate(tasks):
                results[index] = function(task)
                if progress:
                    progress(index + 1, index, results[index])
            return results
        if self.executor is None:
            self.executor = ProcessPoolExecutor(max_workers=build_workers(self.request, MAX_BUNDLES), initializer=_child_started)
        pending = {self.executor.submit(function, task): index for index, task in enumerate(tasks)}
        try:
            for done, future in enumerate(as_completed(pending), 1):
                index = pending.pop(future)
                results[index] = future.result()
                if progress:
                    progress(done, index, results[index])
        except BaseException:
            for future in pending:
                future.cancel()
            raise
        return results

    def close(self):
        if self.executor is not None:
            self.executor.shutdown(wait=True, cancel_futures=True)


def make_bundle(task):
    """Makes a bundle and puts it into the build. In a large build in a process of its own, which
    loads what is needed for it here."""
    from bundle_writer import build_one
    try:
        encoded, entry = build_one(task)
    except BadInput as error:
        return {'bad': error.row()}
    except GameFileDamaged as error:
        return {'damaged': error.reason}
    if encoded is not None:
        entry['_writtenStamp'] = place(Path(task['stage']) / entry['replacement'], bundle=encoded)
    return entry


# Items

def kind_of(name):
    """What a file replaces, by its name, or None for one that is no resource."""
    name = name.lower()
    if name.endswith(OBJECTS):
        return 'objects'
    if name.endswith('.png'):
        return 'texture'
    if name.endswith(('.skel', '.atlas', '.json')):
        return 'spine'
    return 'audio' if name.endswith(audio.EXTENSIONS) else None


def item_of(file, name, mod, binding):
    kind = kind_of(file.name)
    if kind is None:
        raise BadInput(mod, file.name, 'Not a resource this build knows', 'unknownFile')
    target = binding.get('target') or file.name
    return {'file': file, 'name': name, 'mod': mod, 'kind': kind, 'target': target, 'key': normalized(target), 'bundle': binding.get('bundle'),
            'assets': binding.get('assets'), 'pathId': binding.get('pathId'), 'type': binding.get('type'), 'object': binding.get('name'), 'places': []}


class Folders:
    """Which files lie in a folder. Each folder is listed once, instead of asking for every file."""
    def __init__(self, root):
        self.root, self.known = root, {}

    def file(self, relative):
        """A regular file below the root that no link leads to."""
        parts = relative_path(relative).split('/')
        folder, key = self.root, ''
        for part in parts[:-1]:
            if self._kind(folder, key, part) != 'folder':
                raise Failure('inputChanged', 'A Mod folder is missing: ' + relative)
            folder, key = folder / part, key + '/' + part.casefold()
        if self._kind(folder, key, parts[-1]) != 'file':
            raise Failure('inputChanged', 'A Mod file is missing: ' + relative)
        return folder / parts[-1]

    def _kind(self, folder, key, name):
        if key not in self.known:
            found = {}
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        found[entry.name.casefold()] = ('link' if entry.is_symlink() or entry.is_junction() else 'folder' if entry.is_dir(follow_symlinks=False)
                                                        else 'file' if entry.is_file(follow_symlinks=False) else 'other')
            except OSError as error:
                raise Failure('inputChanged', f'A Mod folder cannot be read: {folder.name}') from error
            self.known[key] = found
        return self.known[key].get(name.casefold())


def _pairs(rows):
    return {tuple(sorted((item['file'], item['sha256']) for item in pair)) for pair in rows}


def read_request(request, broken):
    """(items, the only bundles of a patch or None). A file of an unknown kind leaves its Mod out."""
    library = Path(request['library']).resolve(strict=True)
    folders, items, seen = Folders(library), [], set()
    mods = request['mods']
    if not isinstance(mods, list) or len(mods) > 100000:
        raise ValueError('Invalid Mod list')
    for mod in mods:
        name = relative_path(mod['id'])
        if '/' in name or name in seen:
            raise ValueError('Invalid Mod id')
        seen.add(name)
        if name in broken:
            continue
        assets = {str(key).casefold(): paths for key, paths in (mod.get('assets') or {}).items()}
        languages, own, folder = mod.get('voiceFolders'), [], relative_path(mod['folder'])
        try:
            for row in mod['resources']:
                try:
                    path = relative_path(row['file'])
                    bundle = logical_path(relative_path(row['bundle'])) if row.get('bundle') else None
                    target = relative_path(row['target']) if row.get('target') else None
                    if (target and '/' in target) or (bundle and not bundle.lower().endswith('.ab')):
                        raise ValueError('Invalid resource binding')
                except (ValueError, KeyError) as error:
                    raise BadInput(name, str(row.get('file'))[:200], str(error), 'badBinding') from error
                file = folders.file(folder + '/' + path)
                item = item_of(file, f"{name}/{row['file']}", name, {**row, 'bundle': bundle, 'target': target, 'assets': assets.get((bundle or '').casefold())})
                item['voiceFolders'] = languages
                own.append(item)
            items += own
        except BadInput as error:
            if not request.get('skipUnboundMods'):
                raise
            broken[name] = error.row()
    affected = None
    if request.get('patch'):
        affected = {relative_path(value).casefold() for value in request.get('bundles', [])}
        affected.update(logical_path(item['bundle']).casefold() for item in items if item['bundle'])
    return items, affected


# Matching

class Names:
    """The replaceable objects of an original, by the ways a resource can name one."""
    def __init__(self, rows):
        self.by_name, self.by_id, self.clips = {}, {}, {}
        for target, path_id, kind, name in rows:
            self.by_id.setdefault((path_id, kind), []).append((target, name))
            if kind == 'AudioClip':
                self.clips.setdefault(audio.stem(target), []).append(target)
            else:
                self.by_name.setdefault(normalized(target), []).append(target)

    def find(self, item):
        """The targets an item stands for: one when all is well."""
        if item['kind'] == 'objects':
            return ['']
        # An object keeps its path id between platforms and versions. Its name has to agree, so
        # that a number reused by an update never hits something else.
        same = self.by_id.get((str(item['pathId']), item['type']), []) if item.get('pathId') and item.get('type') else []
        if len(same) == 1 and (same[0][1] == item.get('object') or normalized(same[0][0]) == item['key']):
            return [same[0][0]]
        if item['kind'] == 'audio':
            return self.clips.get(audio.stem(item['target']), [])
        found = self.by_name.get(item['key'], [])
        if not found and item['key'].endswith('.json'):
            # A JSON export replaces a binary skeleton as well.
            found = self.by_name.get(item['key'][:-5] + '.skel', [])
        return found


def picture_area(file):
    try:
        with file.open('rb') as stream:
            head = stream.read(24)
        return int.from_bytes(head[16:20], 'big') * int.from_bytes(head[20:24], 'big') if head[12:16] == b'IHDR' else 0
    except OSError:
        return 0


def left_behind(unbound, items):
    """The files a Mod does without on the current game, of those that match nothing in it.
    An update moves effect textures into bundles that operators share, or drops them, while the
    part itself stays as it was; the game's own are used for those. What makes the part has to be
    there in full: models with their atlases and pages, and of loose pictures the large ones. A voice
    line the game no longer has is spared as well.
    A Mod that lost any of that is not in the result, so that it is never half applied."""
    groups = {}
    for item in items:
        groups.setdefault(item['mod'], []).append(item)
    result = {}
    for mod in {item['mod'] for item in unbound}:
        gone = [item for item in unbound if item['mod'] == mod]
        if any(not item['bundle'] or item['places'] for item in gone):
            continue  # Unbound for another reason: it has no bundle, or fits more than once.

        def spare(item):
            peers = [peer for peer in groups[mod] if (peer['bundle'] or '').casefold() == item['bundle'].casefold()]
            if not any(peer['places'] for peer in peers):
                return False
            if item['kind'] == 'audio':
                return True
            if '__texture_' not in item['key']:
                return False
            if any('__texture_' not in peer['key'] for peer in peers):
                return True
            return picture_area(item['file']) * 2 < max(picture_area(peer['file']) for peer in peers)
        if all(item['bundle'] for item in groups[mod]) and all(map(spare, gone)):
            result[mod] = gone
    return result


def usable(entries):
    return [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get('logical'), str) and entry.get('textureLayout') == GENERATION]


def read_index(directory):
    """The bundles of a finished build."""
    try:
        data = json.loads((directory / 'bundle-index.json').read_text(encoding='utf-8'))
        return usable(data['bundles']) if data['schemaVersion'] == 1 else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def read_partial(directory):
    """The bundles a build that stopped had added, each on a line of its own."""
    try:
        lines = (directory / PARTIAL_INDEX).read_text(encoding='utf-8').splitlines()
    except (OSError, ValueError):
        return []
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except ValueError:
            pass  # The build stopped while writing this line.
    return usable(entries)


VOICE_FOLDERS = ('voice', 'voice_cn', 'voice_en', 'voice_kr', 'voice_custom')


class Memory:
    """What requests of one process share: content hashes, names of originals, the index of the library
    build. Other processes write the same files, so each is looked at again when it changed."""
    def __init__(self):
        self.stamps, self.held = {}, {}

    @staticmethod
    def _stamp(file):
        try:
            stat = os.stat(file)
            return stat.st_mtime_ns, stat.st_size
        except (OSError, TypeError):
            return None

    def get(self, kind, file, read):
        """What `read(earlier)` made of a file, until the file changes."""
        now = self._stamp(file)
        if (kind, file) not in self.held or self.stamps.get((kind, file)) != now:
            self.held[kind, file] = read(self.held.get((kind, file)))
            self.stamps[kind, file] = now
        return self.held[kind, file]

    def saved(self, kind, file):
        self.stamps[kind, file] = self._stamp(file)

    def hashes(self, store):
        def read(earlier):
            hashes = FileHashes(store)
            if earlier:
                hashes.known = {**earlier.known, **hashes.known}
            return hashes
        return self.get('hashes', store, read)

    def names(self, file):
        def read(earlier):
            names = NamesIndex(file)
            if earlier:
                names.known = {**earlier.known, **names.known}
            return names
        return self.get('names', file, read)

    def index(self, directory):
        """The finished bundles of a build. Entries are handed out as copies."""
        return self.get('index', str(directory / 'bundle-index.json'), lambda _: read_index(directory))


class Build:
    def __init__(self, request, memory, hashes, names, pool, runtime):
        self.request, self.memory, self.hashes, self.names, self.pool, self.runtime = request, memory, hashes, names, pool, runtime
        # Mods whose files cannot be used, by id.
        self.broken = {}
        self.approved = _pairs(request.get('approvedPairs', []))
        self.roots = game_roots(request.get('gamePath'))
        if not self.roots:
            raise ValueError('Select the current Arknights.exe before preparing PC bundles')
        self.game = Path(request['gamePath']).resolve(strict=True)
        self.scoped, self.skip = bool(request.get('patch')), request.get('dryRun') is True or request.get('skipUnboundMods') is True
        settings = request.get('quality') or {}
        self.settings = settings
        self.mode = 'off' if settings.get('enabled') is False else settings.get('mode') or 'quality'
        self.store, self.variants = TextureStore(runtime), Variants(runtime)
        self.originals, self.aliases, self.moved, self.described = {}, {}, {}, {}
        self.assets = bundle_assets(self.roots) or {}
        self.rules, self.digests = {}, {}
        # Originals that cannot be read, by bundle: (logical path, why). And which Mods wanted them.
        self.damaged, self.lost = {}, []

    def digest(self, file):
        """The content of a Mod file as it is planned with. Asked for many times, looked at once."""
        if file not in self.digests:
            self.digests[file] = self.hashes.digest(file)
        return self.digests[file]

    def rule(self, relative):
        if relative not in self.rules:
            self.rules[relative] = False if self.mode == 'off' else bundle_quality(self.settings, relative)
        return self.rules[relative]

    def own_art(self, relative):
        return self.request.get('originalHD') is True and relative.lower().startswith(('chararts/char_', 'skinpack/char_')) and self.rule(relative) is not False

    # Where resources belong

    def relocate(self, items):
        """A game update may move a bundle's assets into another bundle. The assets it held, remembered
        by the Mod, by earlier builds or by the manifest the game kept from before the update, lead to the
        bundle that holds them now. It is read as the bundle the Mod was made for, so files keep their names."""
        if not self.assets:
            return
        # A patch may name a bundle that lost its last resource, by the name it had before the update.
        missing, remembered = {key for key in self.affected or () if key not in self.assets and not audio.VOICES.fullmatch(key)}, {}
        for item in items:
            if item['bundle'] and (key := item['bundle'].casefold()) not in self.assets:
                missing.discard(key)
                missing.add(item['bundle'])
                if item.get('assets'):
                    remembered[key] = item['assets']
        if missing:
            needed = {name.casefold() for name in missing} - remembered.keys()
            for entries in self.cache.values() if needed else ():
                for entry, _ in entries:
                    for key, paths in (entry.get('assets') or {}).items():
                        if key.casefold() in needed and isinstance(paths, list):
                            remembered[key.casefold()] = paths
            if needed - remembered.keys():
                earlier = earlier_bundle_assets(self.roots)
                for key in needed - remembered.keys():
                    if key in earlier:
                        remembered[key] = earlier[key][1]
            for bundle, (target, paths) in relocations(self.roots, missing, remembered).items():
                self.moved[bundle] = target, paths
                alias = PurePosixPath(bundle).stem, paths
                if alias not in self.aliases.setdefault(target.casefold(), []):
                    self.aliases[target.casefold()].append(alias)
        for item in items:
            if item['bundle'] in self.moved:
                item['bundle'] = self.moved[item['bundle']][0]

    def add_languages(self, items):
        """A voice goes to the language folders the user has, when its own is not installed."""
        result = []
        for item in items:
            match = audio.VOICES.fullmatch(item['bundle'] or '') if item['kind'] == 'audio' else None
            wanted = item.get('voiceFolders')
            if not match or (not wanted and self.locate([item['bundle']])):
                result.append(item)
                continue
            bundles = [f'audio/sound_beta_2/{folder}/{match[2]}' for folder in (wanted or VOICE_FOLDERS)]
            there = [bundle for bundle in bundles if self.locate([bundle])]
            result += [{**item, 'bundle': bundle, 'places': [], 'own': index == 0} for index, bundle in enumerate(there)] or [item]
        return result

    def locate(self, bundles):
        """{logical path: file} of the bundles the game has, by casefolded path."""
        new = [bundle for bundle in bundles if bundle.casefold() not in self.originals]
        if new:
            for bundle in new:
                self.originals[bundle.casefold()] = None
            for relative, file in requested_bundles(self.roots, new):
                self.originals[relative.casefold()] = relative, file
        return {found[0]: found[1] for bundle in bundles if (found := self.originals.get(bundle.casefold()))}

    def leave(self, relative, reason):
        """A damaged original stays as it is. Its Mods are listed, and all other bundles are made."""
        if not self.skip:
            raise GameFileDamaged(relative, reason)
        self.damaged[relative.casefold()] = relative, reason

    def describe(self, relatives):
        """The names of these originals, read at most once for each state of a bundle."""
        wanted = {}
        for relative in relatives:
            key = relative.casefold()
            if key not in self.described:
                name, file = self.originals[key]
                self.described[key] = Names([])
                try:
                    with reading(name):
                        wanted[name] = file, self.hashes.digest(file), self.aliases.get(key, []), listed_md5(self.roots, name, file)
                except GameFileDamaged as error:
                    self.leave(name, error.reason)

        def run(function, tasks):
            return self.pool.run(function, tasks, None if self.scoped else lambda done, *_: report('scan', done, len(tasks)))
        for relative, rows in (self.names.get(wanted, run) if wanted else {}).items():
            if isinstance(rows, dict):
                self.leave(relative, rows['damaged'])
            else:
                self.described[relative.casefold()] = Names(rows)

    def bind_loose(self, items):
        """Finds the bundle of a file that came without a binding, among those of the operators its name
        speaks of and of the Mod's other files. Bound files are not looked at again."""
        loose = [item for item in items if not item['bundle']]
        for item in loose:
            ids = {match.lower() for match in CHARACTER.findall(item['file'].name)} | character_hints(self.request) if CHARACTER.search(item['file'].name) else set()
            near = [peer['bundle'] for peer in items if peer['mod'] == item['mod'] and peer['bundle']]
            found = dict(current_bundles(self.roots, ids, [item['key'], *near]))
            self.originals.update((relative.casefold(), (relative, file)) for relative, file in found.items())
            item['near'] = list(found)
        self.describe(dict.fromkeys(relative for item in loose for relative in item['near']))
        for item in loose:
            places = [(relative, target) for relative in item['near'] for target in self.described[relative.casefold()].find(item)] if item['kind'] != 'objects' else []
            if len(places) == 1:
                item['bundle'] = places[0][0]
            elif not places:
                # It may belong to the one that cannot be read.
                item['bundle'] = next((relative for relative in item['near'] if relative.casefold() in self.damaged), None)
            item['places'] = places

    def match(self, items):
        """Gives every item its places in the current game. Masks and stock effects that travel with
        another file have none of their own and need none."""
        bound = [item for item in items if item['bundle']]
        there = self.locate(list(dict.fromkeys(item['bundle'] for item in bound)))
        self.describe(there)
        names = {relative.casefold(): relative for relative in there}
        by_bundle = {}
        for item in bound:
            relative = names.get(item['bundle'].casefold())
            item['places'] = [(relative, target) for target in self.described[relative.casefold()].find(item)] if relative else []
            if relative:
                by_bundle.setdefault(relative, []).append(item)
        pairs = companions(items)
        for relative, group in by_bundle.items():
            files = {item['file']: item for item in group}
            for item in group:
                pair = pairs.get(item['file'])
                if pair and item['places'] and pair[0] in files:
                    item['pair'] = files[pair[0]], pair[1]
                    if not files[pair[0]]['places']:
                        files[pair[0]]['places'] = [(relative, None)]
            if relative.lower().startswith('arts/ui/namecardskin/'):
                stem = PurePosixPath(relative.lower()).stem
                owners = {item['mod'] for item in group if item['places'] and item['key'] == stem + '__texture_bg.png'}
                for item in group:
                    if not item['places'] and item['mod'] in owners and stock_effect(relative.lower(), item['key'], lambda: self.digest(item['file'])):
                        item['places'] = [(relative, None)]
        # A line that exists in one language and not in another is no loss.
        heard = {item['file'] for item in items if item.get('own') is not None and item['places']}
        for item in items:
            if item.get('own') is not None and not item['places'] and item['file'] in heard:
                item['dropped'] = True

    # What to do

    def output_key(self, relative, content, items):
        """Everything a bundle is made from, but not the names of its files, so that filing a Mod
        differently keeps it. Enlarged pages are compared on their own: they arrive later."""
        rows, order, pairs = set(), {}, set()
        for item in items:
            target = item['places'][0][1]
            digest = self.digest(item['file'])
            rows.add((target or '', item['kind'], digest))
            order.setdefault(target or item['kind'], []).append(digest)
            if item.get('pair'):
                pairs.add((digest, self.digest(item['pair'][0]['file']), item['pair'][1]))
        # Where files compete for one object the last one wins.
        contested = {target: digests for target, digests in order.items() if len(set(digests)) > 1}
        parts = [GENERATION, relative.casefold(), content, [(stem, sorted(paths)) for stem, paths in self.aliases.get(relative.casefold(), [])],
                 sorted(rows), sorted(contested.items()), sorted(pairs), self.rule(relative), self.own_art(relative)]
        return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()

    def check_conflicts(self, relative, items):
        """Only what the user approved, byte for byte, may put two files on one object. The later Mod
        is the one that does not fit."""
        last = {}
        for item in items:
            target = item['places'][0][1]
            if target is None or item['kind'] == 'objects':
                continue
            if target in last and self.digest(last[target]['file']) != self.digest(item['file']):
                pair = tuple(sorted((one['name'], self.digest(one['file'])) for one in (last[target], item)))
                if pair not in self.approved:
                    raise BadInput(item['mod'], item['file'].name, f"Conflicting modifications to the same PC object: {relative} / {target}, already replaced by the Mod {last[target]['mod']}", 'conflict')
            last[target] = item

    def refresh(self, entry, items):
        """Brings the pages of a bundle that is kept up to date: their keys for the present choice of
        quality and where their sources lie now. True when a page has become available."""
        files = {self.digest(item['file']): item for item in items}
        available = False
        for page in entry.get('pages', []):
            page['key'] = hd.key_of(page['role'], self.mode, (page['width'], page['height']), *page['digests'], split=page['split'])
            available |= page['have'] != page['key'] and page['key'] in self.ready
            source = page['source']
            for field, digest in (('file', page['digests'][0]), ('mask', page['digests'][1])):
                if field in source and digest and digest.partition('@')[0] in files:
                    source[field] = str(files[digest.partition('@')[0]]['file'])
            if 'file' in source.get('atlas', {}):
                name = PurePosixPath(source['atlas']['file'].replace('\\', '/')).name
                source['atlas'] = {'file': str(next((item['file'] for item in items if item['file'].name == name), source['atlas']['file']))}
        return available

    def reusable(self, relative, key, items, content):
        """(entry, file) of a finished bundle, or why there is none."""
        reason, found = 'noEntry', []
        for entry, root in self.cache.get(relative.casefold(), []):
            if entry.get('outputKey') == key:
                found.append((entry, lambda entry=entry, root=root: checked_file(root, entry['replacement'])))
            else:
                reason = 'gameBundleChanged' if entry.get('sourceSha256') != content else 'inputsChanged' if reason == 'noEntry' else reason
        kept = self.variants.get(key)
        if kept:
            found.append((kept[0], lambda: kept[1]))
        # The same bundle may exist without and with the pages that were enlarged since.
        for entry, place in found:
            if not readable(entry):
                reason = 'incompleteTextures'
                continue
            try:
                file = place()
                if not file.is_file() or self.hashes.digest(file) != entry['replacementSha256']:
                    reason = 'invalidOutput'
                    if kept and entry is kept[0]:
                        self.variants.forget(key)
                    continue
            except (KeyError, TypeError, ValueError, OSError):
                continue
            entry = json.loads(json.dumps(entry))
            if not self.refresh(entry, items):
                return (entry, file), None
            reason = 'texturesReady'
        return None, reason

    def own_pages(self, relatives):
        """The pages of the game's own bundles that may be enlarged, remembered by their content."""
        wanted, found = {}, {}
        for relative in relatives:
            name, file = self.originals[relative.casefold()]
            key = 'pages:' + self.names.key(relative, self.hashes.digest(file), [])
            if key in self.names.known:
                self.names.used[key] = found[relative] = self.names.known[key]
            else:
                wanted[relative] = key, file
        tasks = [{'relative': relative, 'original': str(file), 'aliases': [], 'items': [], 'rule': True, 'mode': 'quality', 'originalHD': True, 'md5': listed_md5(self.roots, relative, file)}
                 for relative, (_, file) in wanted.items()]
        if tasks:
            for (relative, (key, _)), rows in zip(wanted.items(), self.pool.run(own_pages, tasks, None if self.scoped else lambda done, *_: report('scan', done, len(tasks)))):
                found[relative] = rows or []
                if rows is not None:
                    self.names.known[key] = self.names.used[key] = rows
                    self.names.changed = True
        return found

    def remembered_assets(self, relative):
        """The assets a bundle holds and those of the bundles read as part of it."""
        own = self.assets.get(relative.casefold())
        result = {own[0]: own[1]} if own else {}
        result.update((bundle, sorted(paths)) for bundle, (target, paths) in self.moved.items() if target.casefold() == relative.casefold())
        return result

    def plan(self):
        """(bundles to make, bundles to take over, bundles to give back to the game)."""
        items = self.items
        by_bundle = {}
        for item in items:
            by_bundle.setdefault(item['places'][0][0], []).append(item)
        if self.scoped:
            affected = {self.moved[old][0].casefold() if old in self.moved else key for key in self.affected
                        for old in [next((name for name in self.moved if name.casefold() == key), None)]} | {relative.casefold() for relative in by_bundle}
            there = self.locate(sorted(affected))
            # A voice Mod may be made for a language that is not installed.
            gone = [key for key in affected.difference(relative.casefold() for relative in there) if not audio.VOICES.fullmatch(key)]
            if gone:
                raise Failure('gameChanged', 'A previously loaded game bundle is missing; restart and prepare Mods against the current game version')
            relatives = dict(there)
        else:
            relatives = {relative: self.originals[relative.casefold()][1] for relative in by_bundle}
            if self.request.get('originalHD') is True and not self.request.get('dryRun'):
                relatives.update(self.locate([logical for key, (logical, _) in self.assets.items() if self.own_art(key)]))
        if len(relatives) > MAX_BUNDLES:
            raise ValueError('Too many bundles in a single preparation')
        self.ready = self.store.keys() if self.mode != 'off' else set()
        bare = [relative for relative in relatives if relative not in by_bundle and self.own_art(relative)]
        pages = self.own_pages(bare) if bare else {}
        # Kept in mind even while their bundles are not made again.
        whole = {digest for item in items if item['kind'] == 'spine' and self.names.whole(digest := self.digest(item['file']))}
        make, reuse, removed, self.reasons, self.missing = [], [], [], {}, []
        for relative in sorted(relatives, key=str.casefold):
            file, group = relatives[relative], by_bundle.get(relative, [])
            content = self.hashes.digest(file)
            source = file.relative_to(self.game.parent).as_posix()
            if not group:
                rows = [dict(row, key=hd.key_of(row['role'], self.mode, (row['width'], row['height']), *row['digests'], split=row['split']))
                        for row in pages.get(relative, []) if page_enabled(self.rule(relative), row['target'])]
                if not any(row['key'] in self.ready for row in rows) and not self._holds(relative, rows):
                    self.missing += [(relative, row) for row in rows]
                    if self.scoped:
                        removed.append({'source': source, 'sourceSha256': content, 'logical': relative})
                    continue
            key = self.output_key(relative, content, group)
            found, reason = self.reusable(relative, key, group, content)
            if found:
                entry, own = found
                entry.update(source=source, inputs=sorted({item['name'] for item in group}), assets=self.remembered_assets(relative))
                reuse.append((entry, own))
                continue
            self.reasons[relative] = reason
            make.append({'relative': relative, 'original': str(file), 'originalHash': content, 'sourcePath': source, 'outputKey': key, 'aliases': [
                (stem, sorted(paths)) for stem, paths in self.aliases.get(relative.casefold(), [])], 'items': [self.task_item(item, whole) for item in group],
                'rule': self.rule(relative), 'mode': self.mode, 'originalHD': self.own_art(relative), 'runtime': str(self.runtime) if self.runtime else None,
                'assets': self.remembered_assets(relative), 'donors': self.donors(relative, key)})
        return make, reuse, removed

    def donors(self, relative, key):
        """Earlier bundles: where each may be by now, its hash, its enlarged pages and its pictures."""
        entries = list(self.cache.get(relative.casefold(), []))
        kept = self.variants.get(key)
        if kept and not readable(kept[0]):
            entries.append((kept[0], self.variants.root))
        return [([str(root / entry['replacement']), *([str(self.variants.root / f"{entry.get('outputKey')}.ab")] if self.variants.root else [])], entry['replacementSha256'], entry.get('pages', []), entry.get('pictures', []))
                for entry, root in entries if entry.get('pictures') or any(page.get('have') for page in entry.get('pages', []))]

    def _holds(self, relative, rows):
        """Whether an earlier build has any of these pages. The store lets go of what a bundle holds."""
        held = {page['have'] for entry, _ in self.cache.get(relative.casefold(), []) for page in entry.get('pages', [])}
        return any(row['key'] in held for row in rows)

    def task_item(self, item, whole=()):
        digest = self.digest(item['file'])
        result = {'file': str(item['file']), 'digest': digest, 'whole': digest in whole, 'kind': item['kind'], 'name': item['name'], 'mod': item['mod'], 'target': item['target'],
                  'record': item['places'][0][1]}
        if item.get('pair'):
            mask, inferred = item['pair']
            result['mask'] = {'file': str(mask['file']), 'digest': self.digest(mask['file']), 'inferred': inferred}
        return result

    def choose(self):
        """Binds every item and decides which Mods the current game cannot take."""
        excluded = self.request.get('excludeMods', [])
        if not isinstance(excluded, list) or any(not isinstance(value, str) for value in excluded):
            raise ValueError('Invalid excluded Mod list')
        items, self.affected = read_request(self.request, self.broken)
        items = [item for item in items if item['mod'] not in set(excluded)]
        self.relocate(items)
        items = self.add_languages(items)
        self.bind_loose(items)
        self.match(items)
        items = [item for item in items if not item.get('dropped')]
        hurt = [item for item in items if item['bundle'] and item['bundle'].casefold() in self.damaged]
        self.lost = [(item['mod'], item['bundle']) for item in hurt]
        items = [item for item in items if not item['bundle'] or item['bundle'].casefold() not in self.damaged]
        unbound = [item for item in items if len(item['places']) != 1]
        adapted = left_behind(unbound, items) if unbound else {}
        spared = {id(item) for group in adapted.values() for item in group}
        unbound = [item for item in unbound if id(item) not in spared]
        skipped = {}
        if unbound and not self.skip:
            missing = [item for item in unbound if not item['places']]
            names = ', '.join(f"{item['mod']}/{item['file'].name}" for item in (missing or unbound)[:8])
            if missing:
                raise Failure('unbound', 'No unambiguous current PC binding for: ' + names)
            raise Failure('ambiguous', 'Specify a bundle in the resource manifest for: ' + names)
        for item in unbound:
            entry = skipped.setdefault(item['mod'], {'mod': item['mod'], 'missing': [], 'ambiguous': []})
            entry['ambiguous' if item['places'] else 'missing'].append(item['file'].name)
        self.items = [item for item in items if item['mod'] not in skipped and id(item) not in spared]
        if not self.request.get('dryRun'):
            groups = {}
            for item in self.items:
                groups.setdefault(item['places'][0][0], []).append(item)
            for relative, group in groups.items():
                self.check_conflicts(relative, group)
        self.skipped = [{**entry, 'code': 'unbound' if entry['missing'] else 'ambiguous', 'missing': entry['missing'][:8], 'ambiguous': entry['ambiguous'][:8]}
                        for entry in skipped.values()] + list(self.broken.values())
        self.adapted = [{'mod': mod, 'left': [item['file'].name for item in group]} for mod, group in adapted.items() if mod not in skipped]

    def left_out(self):
        """The Mods that are not in the result, and those that do without a bundle the game has damaged."""
        out = {row['mod'] for row in self.skipped}
        lost = dict.fromkeys((mod, *self.damaged[bundle.casefold()]) for mod, bundle in self.lost if mod not in out)
        return self.skipped + [{'mod': mod, 'code': 'gameFileDamaged', 'error': reason, 'bundle': bundle, 'missing': [], 'ambiguous': []} for mod, bundle, reason in lost]

    # Doing it

    def run(self):
        request = self.request
        dry_run = request.get('dryRun') is True
        # A patch for the running game is a new directory. A build of the library works in its
        # directory, which may hold an earlier build.
        output = None if dry_run else checked_output(request)
        if output and self.scoped and output.exists():
            raise ValueError('The output of a patch must be new')
        resume = request.get('resumeDirectories', [])
        if not isinstance(resume, list) or len(resume) > 64 or any(not isinstance(value, str) or not value for value in resume):
            raise ValueError('Invalid resume directory list')
        # The bundles of the library's own directory come first: those are kept where they are.
        present = output if output and not self.scoped else self.runtime / 'PC-Bundles' if self.runtime else None
        self.cache = {}  # By bundle, the newest first.
        for directory in [*([present] if present else []), *(Path(value).resolve() for value in resume)]:
            for entry in [*(reversed(read_partial(directory)) if directory == output else ()), *self.memory.index(directory)]:
                self.cache.setdefault(entry['logical'].casefold(), []).append((entry, directory))
        if present:
            self.memory.get('verified', str(present / '.qaqr-verified.tsv'), lambda _: self.hashes.learn(present / '.qaqr-verified.tsv'))
        while True:
            try:
                self.choose()
                if dry_run:
                    bundles = {item['places'][0][0] for item in self.items}
                    return {'success': True, 'dryRun': True, 'gameVersion': game_version(self.roots), 'skippedMods': self.left_out(), 'adaptedMods': self.adapted,
                            'resourceCount': len(self.items), 'bundleCount': len(bundles)}
                plan = self.plan()
                if plan[0] and not self.scoped:
                    # What was read until here took longest in a large library. A build that is stopped keeps it.
                    self.hashes.save(only_used=False)
                    self.names.save(only_used=False)
                return self.write(output, *plan)
            except BadInput as error:
                # One Mod's damaged file is no reason to leave the others out. What is finished is found again.
                if not self.skip or error.mod in self.broken:
                    raise
                self.broken[error.mod] = error.row()

    def write(self, output, make, reuse, removed):
        request, in_place = self.request, not self.scoped
        if in_place:
            output.mkdir(parents=True, exist_ok=True)
            stage = output
            # Without its manifest the directory is not a build to launch from.
            (stage / 'manifest.tsv').unlink(missing_ok=True)
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix='.qaqr-bundles-', dir=output.parent))
        # A build that stops keeps what it added: the next one finds it listed here.
        partial = (stage / PARTIAL_INDEX).open('a', encoding='utf-8') if in_place else None
        try:
            if partial and partial.tell():
                partial.write('\n')  # A build that was killed may have stopped in the middle of a line.
            bundles, counts = [], Counter(taken=0, kept=0)

            def finished(entry, listed=False):
                bundles.append(entry)
                if in_place and not listed:
                    self.cache.setdefault(entry['logical'].casefold(), []).insert(0, (entry, stage))
                if partial and not listed:
                    partial.write(json.dumps(entry, ensure_ascii=False) + '\n')
                    partial.flush()
            wanted = {entry['outputKey'] for entry, _ in reuse}
            present = {}
            if in_place:
                # What leaves its place goes to the variants before another bundle takes it.
                for entry, root in (one for entries in self.cache.values() for one in entries):
                    if root == stage:
                        present.setdefault(os.path.normcase(stage / entry['replacement']), entry)
                for task in make:
                    old = stage / 'bundles' / task['relative']
                    entry = present.pop(os.path.normcase(old), None)
                    if entry and entry.get('outputKey') not in (None, task['outputKey']) and old.is_file() and self.variants.keep(entry, old, move=True):
                        counts['kept'] += 1
            for index, (entry, file) in enumerate(reuse):
                if in_place and index % 64 == 0:
                    report('reuse', index, len(reuse))
                target = stage / entry['replacement']
                # A bundle already in its place is left alone, so it stays known to the loader and to the next build.
                if file != target:
                    old = present.pop(os.path.normcase(target), None)
                    if old and old.get('outputKey') != entry['outputKey'] and target.is_file() and self.variants.keep(old, target, move=True):
                        counts['kept'] += 1
                    kept = self.variants.root is not None and file.parent == self.variants.root
                    counts['taken'] += kept
                    if kept and in_place:
                        place(target, lambda temporary: shutil.move(file, temporary))
                        self.variants.forget(entry['outputKey'])
                    elif kept:
                        place(target, lambda temporary: link(file, temporary))
                    else:
                        # A link would give the file in the library build another journal number: it would be read again.
                        place(target, lambda temporary: shutil.copyfile(file, temporary))
                    if in_place:
                        # In its new place it has a new journal number. Read now, neither the loader nor the next launch has to.
                        self.hashes.digest(target)
                finished(entry, listed=file == target)
            threads = kernels.threads() if build_workers(request, len(make)) == 1 else 1
            for task in make:
                if self.hashes.digest(Path(task['original'])) != task['originalHash']:
                    raise Failure('gameChanged', 'Game resources changed during preparation')
                task.update(stage=str(stage), threads=threads)
            if in_place and make:
                report('build', 0, len(make))
            totals, object_types, bad = Counter(originalBytes=0, outputBytes=0, enhancedTextures=0), Counter(), []

            def made(done, index, entry):
                task = make[index]
                # The game must not have changed under the build; its stamp tells without reading it again.
                if self.hashes.digest(Path(task['original'])) != task['originalHash']:
                    raise Failure('gameChanged', 'Game resources changed during preparation')
                if 'bad' in entry:
                    bad.append(entry['bad'])
                elif 'damaged' in entry:
                    self.leave(task['relative'], entry['damaged'])
                    self.lost += [(item['mod'], task['relative']) for item in self.items if item['places'][0][0] == task['relative']]
                    self.items = [item for item in self.items if item['places'][0][0] != task['relative']]
                    if self.scoped:
                        removed.append({'source': task['sourcePath'], 'sourceSha256': task['originalHash'], 'logical': task['relative']})
                elif 'replacement' in entry:
                    stats = entry.pop('_stats')
                    object_types.update(stats.pop('objects'))
                    totals.update(stats)
                    self.hashes.written(entry.pop('_writtenStamp'), entry['replacementSha256'])
                    self.names.note_whole(entry.pop('_whole'))
                    # Listed at once: a build that is stopped is continued from what it finished.
                    finished(entry)
                    if self.scoped:
                        self.variants.keep(entry, stage / entry['replacement'], move=False)
                else:
                    self.missing += [(task['relative'], row) for row in entry['pages']]
                    if self.scoped:
                        removed.append({'source': task['sourcePath'], 'sourceSha256': task['originalHash'], 'logical': task['relative']})
                if in_place:
                    report('build', done, len(make))
            built = [entry for entry in self.pool.run(make_bundle, make, made) if 'replacement' in entry]
            self.store.used({page['have'] for entry in built for page in entry.get('pages', []) if page.get('have')})
            if bad:
                first, *others = bad
                if self.skip:
                    self.broken.update((row['mod'], row) for row in others)
                raise BadInput(first['mod'], first['file'], first['error'], first['code'])
            # The index lists the bundles in the order of the build, whichever finished first.
            bundles[len(bundles) - len(built):] = built
            lines = ['QAQR-ARKNIGHTS-PATCH\t1' if self.scoped else 'QAQR-ARKNIGHTS-BUNDLES\t1', 'GAME\t' + str(self.game)]
            rows = [['BUNDLE', entry['source'], entry['replacement'], entry['sourceSha256'], entry['replacementSha256']] for entry in bundles]
            rows += [['REMOVE', entry['source'], entry['sourceSha256']] for entry in removed]
            for fields in rows:
                if any(mark in value for value in fields for mark in '\t\n\r'):
                    raise ValueError('Invalid manifest field')
                lines.append('\t'.join(fields))
            if in_place:
                # What the library no longer needs goes to the variants, and what a stopped build left unfinished goes for good.
                # A folder keeps the spelling it was made with, whatever a Mod calls the bundle.
                kept = {os.path.normcase(stage / entry['replacement']) for entry in bundles}
                for directory, _, names in os.walk(stage / 'bundles', topdown=False):
                    for name in names:
                        file = os.path.join(directory, name)
                        if os.path.normcase(file) in kept:
                            continue
                        entry = present.get(os.path.normcase(file))
                        if entry and entry.get('outputKey') not in wanted and self.variants.keep(entry, file, move=True):
                            counts['kept'] += 1
                        else:
                            unhindered(lambda: os.unlink(file))
                    try:
                        os.rmdir(directory)
                    except OSError:
                        pass  # It still holds bundles.
                self.hashes.share_verified(stage / '.qaqr-verified.tsv')
            place(stage / 'manifest.tsv', lambda temporary: temporary.write_text('\n'.join(lines) + '\n', encoding='utf-8'))
            if partial:
                partial.close()
            if not in_place:
                unhindered(lambda: stage.rename(output))
            self.tidy(bundles if in_place else None)
            return {'success': True, 'bundleCount': len(bundles), 'reusedBundleCount': len(reuse), 'resourceCount': len(self.items),
                    'rebuildReasons': Counter(self.reasons[entry['logical']] for entry in built),
                    'buildStats': {**totals, 'objects': object_types}, 'variants': dict(counts), 'missingTextures': self.missing_rows(bundles),
                    'bundles': bundles, 'removedBundles': removed, 'skippedMods': self.left_out(), 'adaptedMods': self.adapted,
                    'objectAndResourceRoundTripVerified': True, 'runtimeValidated': False}
        except BaseException:
            if partial:
                partial.close()
            if not in_place:
                shutil.rmtree(stage, ignore_errors=True)
            raise

    def tidy(self, bundles):
        limits = self.request.get('limits') or {}
        try:
            self.variants.trim(int(limits.get('variants', VARIANT_LIMIT)))
            if bundles is not None:
                held = {page['have'] for entry in bundles for page in entry.get('pages', []) if page.get('have')}
                self.store.trim(int(limits.get('textures', TEXTURE_LIMIT)), held)
        except OSError:
            pass  # Another process or the manager emptied a store meanwhile. The build is complete.

    def missing_rows(self, bundles):
        """What a request `enhance` has to make for these bundles to be complete."""
        rows = [(entry['logical'], page, entry) for entry in bundles for page in entry.get('pages', []) if page['have'] != page['key']]
        rows += [(relative, page, None) for relative, page in self.missing]
        result, seen, mods = [], set(), {}
        for item in self.items:
            mods.setdefault(str(item['file']), item['mod'])
        for bundle, page, entry in rows:
            if page['key'] in seen:
                continue
            seen.add(page['key'])
            row = {field: page[field] for field in ('key', 'target', 'role', 'width', 'height', 'toWidth', 'toHeight', 'digests', 'split', 'source')}
            mod = mods.get(page['source'].get('file')) if entry else None
            result.append({'bundle': bundle, **({'mod': mod} if mod else {}), **row})
        return result


def own_pages(task):
    """The pages of an original that may be enlarged, without a choice of quality. None for one that
    cannot be read: it stays as it is."""
    from bundle_writer import Writer
    try:
        with reading(task['relative']):
            healthy(task['original'], task['md5'])
            writer = Writer(task)
            writer.winners = {}
            writer.own_pages()
    except GameFileDamaged:
        return None
    return [{**row, 'have': None, 'key': None} for row in writer.pages.rows]


def checked_output(request):
    """The folder of a result. What a build does not need is removed there, so no Mod may lie in it."""
    output, library = Path(request['output']).resolve(), Path(request['library']).resolve()
    if output.is_relative_to(Path(request['gamePath']).resolve().parent) or output.is_relative_to(library) or library.is_relative_to(output):
        raise ValueError('Output must be outside the game and Mod library')
    return output


def runtime_of(request):
    """The manager's data folder. Requests of the older form name only the hash store in it."""
    if request.get('runtime'):
        return Path(request['runtime']).resolve()
    store = request.get('hashStore')
    return Path(store).resolve().parent if store and Path(store).name == 'file-hashes.tsv' else None


def build_bundles(request, memory=None):
    """A build of the library, a patch for the running game (`patch`), or with `dryRun` only the plan of
    a build. `hashStore` names the file that remembers content hashes between builds."""
    runtime = runtime_of(request)
    memory = memory or Memory()
    store = request['hashStore'] if 'hashStore' in request else str(runtime / 'file-hashes.tsv') if runtime else None
    index = str(runtime / 'bundle-names.json') if runtime else None
    hashes, names = memory.hashes(store), memory.names(index)
    dry_run, whole, read = request.get('dryRun') is True, not request.get('patch'), hashes.read
    pool = Pool(request)
    try:
        result = Build(request, memory, hashes, names, pool, runtime).run()
    except BaseException:
        if hashes.read != read:
            hashes.save(only_used=False)  # What a failed build read is still true of those files.
        raise
    finally:
        pool.close()
        names.save(only_used=False)
        memory.saved('names', index)
    building = whole and not dry_run
    if building or hashes.read != read:
        hashes.save(only_used=building)
    memory.saved('hashes', store)
    if whole and len(request['mods']) > 1 and not result['skippedMods']:
        names.save(only_used=True)
        memory.saved('names', index)
    return {**result, 'filesRead': hashes.read - read}


def prepare(request, memory=None):
    """Complete patches for other choices of versions, made ahead of a switch. One that cannot be made
    does not stop the others."""
    runtime = runtime_of(request)
    if runtime is None:
        raise ValueError('The data folder is needed to prepare versions')
    output = checked_output(request)
    memory = memory or Memory()
    common = {field: value for field, value in request.items() if field not in ('sets', 'output', 'action')}
    done, failed = [], []
    for index, one in enumerate(request['sets']):
        name = relative_path(one['id'])
        if '/' in name:
            raise ValueError('Invalid name of a prepared patch')
        folder = output / name
        try:
            if folder.exists():
                shutil.rmtree(folder)
            result = build_bundles({**common, 'patch': True, 'mods': one['mods'], 'bundles': one['bundles'], 'output': str(folder)}, memory)
            (folder / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': result['bundles']}, ensure_ascii=False), encoding='utf-8')
            done.append({'id': name, 'manifest': str(folder / 'manifest.tsv'), 'bundles': result['bundles'], 'removedBundles': result['removedBundles'],
                         'skippedMods': result['skippedMods'], 'missingTextures': result['missingTextures']})
        except DAMAGE as error:
            failed.append({'id': name, 'code': 'failed', **{field: value for field, value in answer(error).items() if field != 'success'}})
        report('prepare', index + 1, len(request['sets']))
    return {'success': True, 'sets': done, 'failed': failed}


_MEMORY = None


def serve(request):
    """Answers patches, plans and prepared versions in a process that stays. Hashes, names and the
    index of the build are read again only when their files changed. The caller clears the lists of
    the game (pc_layout.clear_game_cache) when its version changes."""
    global _MEMORY
    _MEMORY = _MEMORY or Memory()
    if request.get('action') == 'prepare':
        return prepare(request, _MEMORY)
    if request.get('action') != 'build-bundles' or not (request.get('patch') is True or request.get('dryRun') is True):
        raise ValueError('Only patches, plans and prepared versions are served')
    return build_bundles(request, _MEMORY)
