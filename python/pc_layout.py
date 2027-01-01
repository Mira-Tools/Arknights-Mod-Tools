"""PC resource paths, with downloaded bundles taking precedence over install data."""
import json
import mmap
import os
import re
import stat
import struct
from functools import lru_cache
from pathlib import Path, PurePosixPath
from story_portraits import operator_id

RESOURCE_MANIFEST = '.qaqr-resources.json'
HOT_UPDATE_LIST = 'hot_update_list.json'
# What lies in the download folder, under the names the files were stored by.
STORED_LIST = 'persistent_res_list.json'
CHARACTER = re.compile(r'char_\d+_[a-z0-9]+', re.I)
CHARACTER_DIRS = ('chararts', 'skinpack', 'charpack', 'arts/dynchars', 'refs/fx/texture/overseas')
SHARED_BUNDLES = ('arts/charavatars/avatar_hub.ab', 'arts/charportraits/portraits_hub.ab', 'arts/dynchars/effect.ab')
# Since 26-11-22 most game bundles carry a content tag in their file name
# (avatar_hub.ac3494.ab), which changes with the game version. Mods, bindings
# and earlier builds name a bundle by its logical path, without the tag.
CONTENT_TAG = re.compile(r'\.[0-9a-f]{6}(?=\.ab$)', re.I)


def logical_path(value):
    return CONTENT_TAG.sub('', value)


def logical_stem(file):
    return PurePosixPath(logical_path(file.name)).stem


@lru_cache(maxsize=4)
def _listing(root_value):
    """Version, physical names, manifest name and file identities for a readable list."""
    try:
        data = json.loads((Path(root_value) / HOT_UPDATE_LIST).read_bytes())
        if not isinstance(data['abInfos'], list) or type(data['versionId']) not in (str, int):
            return None
        names, revisions = {}, {}
        for info in data['abInfos']:
            name = info.get('name') if isinstance(info, dict) else None
            if not isinstance(name, str) or not name.lower().endswith('.ab'):
                continue
            name = name.replace('\\', '/').casefold()
            if ':' in name or any(not part or part.endswith((' ', '.')) for part in name.split('/')):
                continue
            key = logical_path(name)
            names[key] = name
            if isinstance(info.get('hash'), str) and info['hash']:
                size = info.get('abSize')
                if isinstance(size, str) and size.isascii() and size.isdigit() and len(size) <= 19:
                    size = int(size)
                revisions[key] = info['hash'], info.get('md5'), size
            else:
                revisions.pop(key, None)
        manifest = data.get('manifestName')
        if not isinstance(manifest, str) or not re.fullmatch(r'[0-9a-f]{32}\.idx', manifest, re.I):
            manifest = None
        return str(data['versionId']), names, manifest, revisions
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def listed_md5(roots, logical, file):
    """The MD5 the game lists for a file of its own, or None without a list."""
    for root in roots:
        if Path(file).is_relative_to(root):
            listing = _listing(str(root))
            md5 = (listing[3].get(logical.casefold()) or (None, None))[1] if listing else None
            return md5.lower() if isinstance(md5, str) and md5 else None
    return None


def _older(left, right):
    # Standard version ids are fixed-width timestamps. A numeric build
    # counter can grow by a digit between the installed and downloaded lists.
    if left.isascii() and right.isascii() and left.isdigit() and right.isdigit():
        a, b = left.lstrip('0'), right.lstrip('0')
        return (len(a), a) < (len(b), b)
    return left < right


def game_version(roots):
    """The newest hot update list version among the roots in use, or ''."""
    version = ''
    for root in roots:
        listing = _listing(str(root))
        if listing and _older(version, listing[0]):
            version = listing[0]
    return version


def read_manifest(data, operators_only=False):
    """Bundle asset paths from the game's resource manifest (Torappu
    ResourceManifest, a FlatBuffer after a 128-byte signature): each logical
    bundle with the asset paths it holds."""
    buf = data
    def u32(position):
        return struct.unpack_from('<I', buf, position)[0]
    def field(table, slot):
        vtable = table - struct.unpack_from('<i', buf, table)[0]
        offset = 4 + 2 * slot
        return struct.unpack_from('<H', buf, vtable + offset)[0] if offset < struct.unpack_from('<H', buf, vtable)[0] else 0
    def string(table, slot):
        offset = field(table, slot)
        if not offset:
            return None
        position = table + offset + u32(table + offset)
        return bytes(buf[position + 4:position + 4 + u32(position)]).decode('utf-8')
    def tables(table, slot):
        offset = field(table, slot)
        if not offset:
            return []
        position = table + offset + u32(table + offset)
        start = position + 4
        end = start + u32(position) * 4
        if end > len(buf):
            raise ValueError('Truncated manifest table vector')
        return (at + offset for at, (offset,) in zip(range(start, end, 4), struct.iter_unpack('<I', buf[start:end])))
    root = 128 + u32(128)
    bundles = [string(table, 0) for table in tables(root, 1)]
    if operators_only:
        prefixes = ('chararts/', 'skinpack/', 'arts/dynchars/', 'avg/characters/')
        bundles = [name if name and name.lower().startswith(prefixes) else None for name in bundles]
    assets = {}
    # Asset rows share a handful of vtables. Read each layout once and resolve
    # each owning bundle on its first appearance, preserving asset and bundle order.
    slots = {}
    paths = [None] * len(bundles)
    signed = struct.Struct('<i').unpack_from
    for table in tables(root, 2):
        vtable = table - signed(buf, table)[0]
        offsets = slots.get(vtable)
        if offsets is None:
            offsets = slots[vtable] = (field(table, 1), field(table, 3))
        owner, name = offsets
        if not name:
            continue
        index = signed(buf, table + owner)[0] if owner else 0
        if not 0 <= index < len(bundles) or not bundles[index]:
            continue
        at = table + name
        at += u32(at)
        path = bytes(buf[at + 4:at + 4 + u32(at)]).decode('utf-8')
        if not path:
            continue
        if paths[index] is None:
            logical = logical_path(bundles[index])
            paths[index] = assets.setdefault(logical.casefold(), (logical, []))[1]
        paths[index].append(path)
    return assets


def _read_manifest(root_value, operators_only=False):
    listing = _listing(root_value)
    if not listing or not listing[2]:
        return None
    try:
        file = checked_file(Path(root_value), listing[2])
        with file.open('rb') as source:
            if not 136 <= os.fstat(source.fileno()).st_size <= 256 * 1024 * 1024:
                return None
            with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
                return read_manifest(data, operators_only)
    except (OSError, ValueError, struct.error, UnicodeDecodeError, IndexError):
        return None  # Without it, bundles are only found by name.


@lru_cache(maxsize=4)
def _manifest(root_value):
    return _read_manifest(root_value)


def bundle_assets(roots, *, operators_only=False):
    """Each logical bundle in the game's current manifest, by its casefolded
    path, as (logical path, asset paths); None without a readable manifest."""
    wanted = None
    for root in roots:
        listing = _listing(str(root))
        name = listing[2] if listing else None
        if not name:
            continue
        wanted = wanted or name.casefold()
        if name.casefold() != wanted:
            continue  # A pending manifest must not expose the previous version's bindings.
        manifest = _read_manifest(str(root), True) if operators_only else _manifest(str(root))
        if manifest is not None:
            return manifest
        if not operators_only:
            _manifest.cache_clear()
    return None


def operator_parts(game_path):
    """Index parts from the current manifest once, without unpacking any AB."""
    parts = _operator_parts(game_path)
    if not parts:
        _operator_parts.cache_clear()  # The current manifest may still be downloading.
    return parts


@lru_cache(maxsize=1)
def _operator_parts(game_path):
    assets = bundle_assets(game_roots(game_path), operators_only=True) or {}
    result = {}
    for bundle, (_, paths) in assets.items():
        if bundle.startswith('avg/characters/') and bundle.endswith('.ab'):
            owner = operator_id(bundle.rsplit('/', 1)[-1][:-3])
            if owner:
                result.setdefault(owner, set()).add(bundle)
            continue
        match = re.fullmatch(r'(chararts|skinpack|arts/dynchars)/(char_\d+_[a-z0-9]+)(.*?)\.ab', bundle)
        if not match:
            continue
        family, operator, suffix = match.groups()
        parts = result.setdefault(operator, set())
        if family == 'arts/dynchars':
            parts.add(bundle+'::dynamic::'+operator+re.sub(r'_[12]$', '', suffix).replace('@','#'))
            continue
        for asset in paths:
            if not asset.lower().endswith('.prefab'):
                continue
            name = asset.lower().rsplit('/', 1)[-1].removesuffix('.prefab').replace('@','#')
            if name.startswith('illust_'):
                role = 'illustration'
                name = re.sub(r'(?<=\d)b$|_spb?$', '', name[7:])
            elif name.startswith('build_'):
                role, name = 'base', name[6:]
            elif '/battle/prefabs/skins/character/' in asset.lower():
                role = 'battle'
            else:
                continue
            if family == 'chararts' and role != 'illustration':
                name = operator
            if name == operator or name.startswith(operator+'_'):
                parts.add(bundle+'::'+role+'::'+name)
    return {k: sorted(v) for k,v in result.items() if v}


def earlier_bundle_assets(roots):
    """Asset paths by logical bundle from a manifest the game kept from before
    an update: the downloads that game_roots no longer uses."""
    downloaded = Path(roots[-1]).parents[2] / 'PersistentData/Bundles'
    if any(Path(root) == downloaded for root in roots):
        return {}
    return _manifest(str(downloaded)) or {}


def relocations(roots, bundles, remembered):
    """For each logical bundle the game no longer has, the one bundle that now
    holds every asset it held, with those assets. remembered maps a logical
    bundle to its earlier asset paths."""
    current = bundle_assets(roots)
    if not current:
        return {}
    missing = {}
    wanted = set()
    for bundle in bundles:
        key = bundle.casefold()
        if key in current:
            continue
        paths = frozenset(path.casefold() for path in remembered.get(key, ()))
        if paths:
            missing[bundle] = paths
            wanted.update(paths)
    if not wanted:
        return {}
    # Usually the entire library is still in place. Even after a repack, only
    # retain owners for the assets we actually need. A shared path is ambiguous.
    owner = {}
    for logical, paths in current.values():
        for path in paths:
            key = path.casefold()
            if key in wanted and owner.setdefault(key, logical) != logical:
                owner[key] = None
    moved = {}
    for bundle, paths in missing.items():
        # Assets the update removed are left to the resource checks that follow.
        targets = {owner[path] for path in paths if path in owner}
        if len(targets) == 1 and None not in targets:
            moved[bundle] = (next(iter(targets)), paths)
    return moved


def _superseded(roots, root, key, listing):
    """A changed distribution hash may describe the exact same installed AB."""
    if root == roots[0] or listing is None:
        return False
    newest = _listing(str(roots[0]))
    wanted = newest[3].get(key) if newest else None
    stored = listing[3].get(key)
    if not wanted or not stored or wanted[0] == stored[0]:
        return False
    # abSize is the unpacked file length. totalSize can differ with compression.
    _, md5, size = wanted
    return not (isinstance(md5, str) and md5 and isinstance(stored[1], str) and md5.lower() == stored[1].lower()
                and type(size) is int and type(stored[2]) is int and size > 0 and size == stored[2])


@lru_cache(maxsize=4)
def _stored(root_value, stamp):
    """(name, MD5, size) by logical path from the game's record of its downloads."""
    found = {}
    try:
        for info in json.loads((Path(root_value) / STORED_LIST).read_bytes())['abInfos']:
            name, md5, size = info.get('name'), info.get('md5'), info.get('abSize')
            if isinstance(name, str) and name.lower().endswith('.ab') and isinstance(md5, str) and md5:
                found[logical_path(name).casefold()] = name, md5.lower(), size
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return found


def _stored_name(root, key, listing):
    """The name a listed bundle really has on disk. Files downloaded before names carried a content tag
    keep their old one as long as their content is the listed one: all voices, and some others."""
    wanted = listing[3].get(key)
    if not wanted or not isinstance(wanted[1], str):
        return None
    try:
        information = os.stat(root / STORED_LIST)
    except OSError:
        return None
    name, md5, size = _stored(str(root), (information.st_mtime_ns, information.st_size)).get(key, (None, None, None))
    return name if name and md5 == wanted[1].lower() and (wanted[2] is None or size is None or size == wanted[2]) else None


def _listed(root, relative, roots):
    """A file counts when its root lists it, or when the root has no list."""
    listing = _listing(str(root))
    key = logical_path(relative).casefold()
    if listing is None:
        return True
    if key not in listing[1] or _superseded(roots, root, key, listing):
        return False
    return listing[1][key] == relative.casefold() or (_stored_name(root, key, listing) or '').casefold() == relative.casefold()


def _current_file(root, logical, roots):
    """The file a root holds for a logical bundle path, under its tagged name when it has one."""
    listing = _listing(str(root))
    if listing is None:
        file = checked_file(root, logical)
    else:
        name = listing[1].get(logical.casefold())
        if not name or _superseded(roots, root, logical.casefold(), listing):
            return None
        file = checked_file(root, name)
        if not file.is_file():
            name = _stored_name(root, logical.casefold(), listing)
            file = checked_file(root, name) if name else file
    return file if file.is_file() else None


# What no relative path has: a drive or stream, a control character, an empty part, or one that ends
# in a dot or blank, which Windows drops ('.' and '..' among them).
NOT_RELATIVE = re.compile(r'[\x00-\x1f\\:]|(?:^|[/ .])(?:/|$)')


def relative_path(value):
    if not isinstance(value, str) or NOT_RELATIVE.search(value):
        raise ValueError('Invalid resource-relative path')
    return value


def _linked(path):
    try:
        information = os.lstat(path)
    except OSError:
        return False  # Nothing is there; the caller finds that out.
    return stat.S_ISLNK(information.st_mode) or getattr(information, 'st_reparse_tag', 0) == stat.IO_REPARSE_TAG_MOUNT_POINT


def checked_file(root, relative):
    """The file at a relative path that has no parent references and passes through no link
    below root, so it cannot lie outside root."""
    file = root / relative_path(relative)
    current = file
    while current != root:
        if _linked(current):
            raise ValueError('Linked resource is not supported')
        current = current.parent
    return file


def game_roots(game_path):
    if not game_path:
        return []
    exe = Path(game_path).resolve()
    if exe.name.lower() != 'arknights.exe' or not exe.is_file():
        raise ValueError('Select Arknights.exe')
    data = exe.parent / 'Arknights_Data'
    downloaded, installed = data / 'PersistentData/Bundles', data / 'StreamingAssets/AB/Windows'
    # Downloads from before a game update are what the game replaces, not what it loads.
    old, new = _listing(str(downloaded)), _listing(str(installed))
    if old and new and _older(old[0], new[0]):
        return [installed]
    return [downloaded, installed]


def character_hints(request):
    values = request.get('characterIds', [])
    if not isinstance(values, list) or len(values) > 1000 or any(not isinstance(value, str) or not CHARACTER.fullmatch(value) for value in values):
        raise ValueError('Invalid operator identities')
    return {value.lower() for value in values}


@lru_cache(maxsize=4)
def _bundle_index(root_values):
    """Index names, not file availability. Downloads can finish between requests."""
    by_name = {}
    for value in root_values:
        listing = _listing(value)
        root = Path(value)
        if listing is not None:
            names = listing[1]
        elif root.is_dir():
            names = (file.relative_to(root).as_posix() for file in root.rglob('*.ab'))
        else:
            continue
        for name in names:
            key = name if listing else logical_path(name).casefold()
            # For a root without a list, keep the actual, possibly tagged, name.
            by_name.setdefault(key.rsplit('/', 1)[-1], []).append((root, name))
    return by_name


@lru_cache(maxsize=4)
def _character_bundles(root_value):
    """Only full paths under the character folders, never a basename match."""
    by_id = {}
    listing = _listing(root_value)
    if listing is not None:
        for logical in listing[1]:
            parent, _, name = logical.rpartition('/')
            if parent not in CHARACTER_DIRS and not parent.startswith('refs/fx/texture/overseas/'):
                continue
            for identity in CHARACTER.findall(name):
                by_id.setdefault(identity, []).append(logical)
    return by_id


def clear_game_cache():
    """The same install path can contain a different hot update after a game patch."""
    _listing.cache_clear()
    _stored.cache_clear()
    _manifest.cache_clear()
    _bundle_index.cache_clear()
    _character_bundles.cache_clear()
    _operator_parts.cache_clear()


def requested_bundles(roots, requested):
    found = {}
    unresolved = []

    def locate(value):
        for root in roots:
            file = _current_file(root, value, roots)
            if file:
                return value, file
        return None

    for value in requested:
        if not isinstance(value, str) or not value.lower().endswith('.ab'):
            continue
        value = logical_path(relative_path(value))
        pair = locate(value)
        if pair:
            found[value.casefold()] = pair
            continue
        # An archive often adds a wrapper directory. Prefer the longest complete
        # listed path, even if its current revision is still downloading.
        key = value.casefold()
        listings = [_listing(str(root)) for root in roots]
        if any(listing and key in listing[1] for listing in listings):
            continue
        if any(not listing and root.is_dir() for root, listing in zip(roots, listings)):
            unresolved.append(value)
            continue
        while '/' in key:
            key = key.split('/', 1)[1]
            if any(listing and key in listing[1] for listing in listings):
                pair = locate(key)
                if pair:
                    found[key] = pair
                break
        else:
            unresolved.append(value)
    if not unresolved:
        return list(found.values())
    by_name = _bundle_index(tuple(str(root) for root in roots))
    for value in unresolved:
        value = value.casefold()
        available = {}
        folder = value.rpartition('/')[0].rsplit('/', 1)[-1]
        for root, name in by_name.get(value.rsplit('/', 1)[-1], ()):
            logical = logical_path(name)
            key = logical.casefold()
            if folder in ('skinpack', 'chararts', 'charpack', 'npcpack', 'dynchars') and folder != key.rpartition('/')[0].rsplit('/', 1)[-1]:
                continue
            if key not in available and (file := _current_file(root, name, roots)):
                available[key] = (logical, file)
        candidates = list(available.values())
        exact = [item for item in candidates if value == item[0].casefold() or value.endswith('/' + item[0].casefold())]
        if len(exact) == 1:
            candidates = exact
        elif len(candidates) > 1:
            parts = value.split('/')
            def score(item):
                other = item[0].casefold().split('/')
                count = 0
                for a, b in zip(reversed(parts), reversed(other)):
                    if a != b: break
                    count += 1
                return count
            best = max(map(score, candidates))
            candidates = [item for item in candidates if score(item) == best]
        if len(candidates) == 1:
            relative, file = candidates[0]
            found[relative.casefold()] = (relative, file)
    return list(found.values())


def current_bundles(roots, ids, requested=()):
    """Return one physical source for each full logical bundle path."""
    ids = {value.lower() for value in ids}
    requested = set(requested)
    found = {relative.casefold(): (relative, file) for relative, file in requested_bundles(roots, requested)}
    for root in roots:
        listed = _listing(str(root)) if ids else None
        if listed:
            by_id = _character_bundles(str(root))
            for identity in ids:
                for logical in by_id.get(identity, ()):
                    if logical not in found and (file := _current_file(root, logical, roots)):
                        found[logical] = (logical, file)
        for category in CHARACTER_DIRS if ids and not listed else ():
            directory = checked_file(root, category)
            if not directory.is_dir():
                continue
            iterator = directory.rglob('*.ab') if category.startswith('refs/') else directory.glob('*.ab')
            for file in iterator:
                # Neither the .ab extension nor a six-digit content tag can hold a character id.
                if not any(match.lower() in ids for match in CHARACTER.findall(file.name)):
                    continue
                relative = file.relative_to(root).as_posix()
                checked_file(root, relative)
                if _listed(root, relative, roots):
                    found.setdefault(logical_path(relative).casefold(), (logical_path(relative), file))
        for relative in SHARED_BUNDLES:
            prefix = 'charavatars_' if 'charavatars' in relative else 'charportraits_' if 'charportraits' in relative else 'effect__texture_'
            if relative not in requested and PurePosixPath(relative).name not in requested and not any(value.startswith(prefix) for value in requested):
                continue
            file = _current_file(root, relative, roots)
            if file:
                found.setdefault(relative.casefold(), (relative, file))
    return [found[key] for key in sorted(found)]


def read_bindings(root, *, max_manifests=1000, known=(), manifests=None, managed=None, include_aliases=False):
    """Read metadata next to each imported Mod, including deployed Mod subfolders.
    known holds files a listing of root already found to be regular files reached through
    no link (worker.source_files); only a bound file outside it is looked at on its own."""
    bindings = {}

    def add(parent, items, assets, supplied=False):
        if not isinstance(items, list) or len(items) > 20000 or not isinstance(assets, dict):
            raise ValueError('Invalid resource manifest')
        assets = {str(key).casefold(): value for key, value in assets.items()}
        seen = set() if supplied else None
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('Invalid resource binding')
            file = parent / relative_path(item.get('file'))
            bundle = relative_path(item.get('bundle'))
            target = relative_path(item.get('target'))
            if '/' in target or not bundle.lower().endswith('.ab'):
                raise ValueError('Invalid resource binding')
            if supplied:
                # Manager input can only describe files in the link-free scan.
                # It cannot introduce a new path. Physical bindings win, just
                # as they do for preview-index.
                if file in seen:
                    raise ValueError('Duplicate managed binding')
                seen.add(file)
                if file in bindings or file not in known:
                    continue
            elif file in bindings or (file not in known and not checked_file(parent, item['file']).is_file()):
                raise ValueError('Missing or duplicate resource binding')
            binding = bindings[file] = {'bundle': bundle, 'target': target}
            if item.get('pathId') is not None:
                if not re.fullmatch(r'-?\d{1,19}', str(item['pathId'])) or not all(isinstance(item.get(key, ''), str) for key in ('type', 'name')):
                    raise ValueError('Invalid resource binding')
                binding.update({key: item[key] for key in ('pathId', 'type', 'name') if item.get(key) is not None})
            paths = assets.get(bundle.casefold())
            if isinstance(paths, list) and 0 < len(paths) <= 10000 and all(isinstance(path, str) and path for path in paths):
                binding['assets'] = paths
            if include_aliases and item.get('appearanceAliases') is not None:
                aliases = item['appearanceAliases']
                if not isinstance(aliases, list) or len(aliases) > 32 or any(
                        not isinstance(alias, str) or not 0 < len(alias) <= 512 or any(ord(c) < 32 for c in alias)
                        for alias in aliases):
                    raise ValueError('Invalid appearance aliases')
                binding['appearanceAliases'] = aliases

    def visit(directory):
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    if entry.name == RESOURCE_MANIFEST:
                        raise ValueError('Linked resource is not supported')
                elif entry.is_dir(follow_symlinks=False):
                    if not entry.name.lower().startswith(('disable_', 'disabled_')):
                        visit(entry.path)
                elif entry.name == RESOURCE_MANIFEST:
                    manifests.append(Path(entry.path))
    # A managed deployment collects these in the same walk as its input files.
    if manifests is None:
        manifests = []
        visit(root)
    manifests.sort()
    if len(manifests) > max_manifests:
        raise ValueError('Too many resource manifests')
    for manifest in manifests:
        if manifest.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('Resource manifest is too large')
        data = json.loads(manifest.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('schemaVersion') != 1:
            raise ValueError('Invalid resource manifest')
        add(manifest.parent, data.get('resources'), data.get('bundleAssets', {}))
    if managed is not None:
        if not isinstance(managed, dict):
            raise ValueError('Invalid managed bindings')
        add(root, managed.get('bindings'), managed.get('bindingAssets', {}), supplied=True)
    return bindings
