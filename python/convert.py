"""Takes a Mod apart into the resources a build can use, bound to the game objects they replace.

A Mod comes as Unity bundles of the Android or PC client, as an edit package of an asset editor
(.emip), or as loose files. Bindings use the path id of an object, which is the same on both
platforms, and names where there is none. What equals the game's own resource is left out.

`convert` does it in one pass: every raw bundle becomes a folder of its own with its resources and
their bindings. `analyse` answers with the plan alone and writes what the caller chose from it in a
second request.
"""
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

from PIL import Image, ImageChops

import audio
import pictures
import stock
import worker
from errors import DAMAGE, Reason, code_of, text
from pc_layout import (
    CHARACTER, RESOURCE_MANIFEST, _bundle_index, _current_file, bundle_assets, character_hints, current_bundles,
    game_roots, game_version, logical_path, read_bindings, relative_path, relocations)
from texture_pairs import companions, normalized, read_rgba, scaled, stock_effect, use_mask

BUNDLE_MAGIC = (b'UnityFS\0', b'UnityWeb', b'UnityRaw', b'UnityArc')
MODELS = {'.atlas', '.skel', '.json'}
SOUNDS = {'.wav', '.ogg', '.mp3', '.fsb'}
RESOURCES = {'.png', '.txt', '.ini'} | MODELS | SOUNDS
VOICE = re.compile(r'^(audio/(?:[^/]+/)*)voice[^/]*/([^/]+\.ab)$', re.I)
# How packages of recordings name the language of a folder.
LANGUAGES = {name: folder for folder, names in {
    'voice': 'voice jp ja jpn japanese 日语 日文 日本語', 'voice_cn': 'voice_cn cn zh chs chinese 中文 汉语 中配', 'voice_en': 'voice_en en eng english 英语 英文',
    'voice_kr': 'voice_kr kr ko kor korean 韩语 韩文', 'voice_custom': 'voice_custom'}.items() for name in names.split()}
MAX_INPUTS = 1000


def is_bundle(file):
    """Mods rename bundles: only a name that says something else saves looking inside."""
    suffix = file.suffix.lower()
    if suffix in worker.BUNDLE_EXTS:
        return True
    if suffix in RESOURCES or suffix in pictures.OTHER_FORMATS or suffix == '.emip':
        return False
    with file.open('rb') as stream:
        return stream.read(8) in BUNDLE_MAGIC


def identity(env):
    """The logical path a bundle was made under. It is kept inside, whatever its file is called now,
    with the paths of its assets."""
    for asset in env.assets:
        for obj in asset.objects.values():
            if obj.type.name == 'AssetBundle':
                data = obj.read()
                name = logical_path((data.m_Name or getattr(data, 'm_AssetBundleName', None) or '').replace('\\', '/'))
                try:
                    name = relative_path(name)
                except ValueError:
                    return None, ()
                return name if name.lower().endswith('.ab') else None, [path for path, _ in data.m_Container]
    return None, ()


class Records:
    """The records of one or several bundles, by path id and by name."""

    def __init__(self, records):
        self.all, self.by_id, self.by_name = records, {}, {}
        for record in records:
            if record.get('pathId') is not None and not record.get('earlierName'):
                self.by_id.setdefault((record['pathId'], record.get('type')), record)
            name = normalized(record['target'])
            self.by_name.setdefault(audio.stem(name) if record['kind'] == 'audio' else name, []).append(record)


class Baseline:
    """The game's own resources, read when a resource needs them."""

    def __init__(self, roots, ids=(), requested=(), exact=None):
        self.roots, self.ids, self.requested, self.exact = roots, set(ids), requested, exact
        # By logical path in lower case: what was read, and what stands for a bundle asked for.
        self.bundles, self.envs, self.files, self.answers, self.warnings = {}, {}, {}, {}, []
        self.named = None

    def read(self, logical, file, aliases=()):
        key = logical.casefold()
        if key not in self.bundles:
            self.bundles[key], self.files[key] = Records([]), file
            try:
                records, _, _, self.envs[key] = worker.bundle_records(file, return_env=True, **({'aliases': aliases} if aliases else {}))
                self.bundles[key] = Records([dict(record, bundle=logical) for record in records])
            except Exception as error:
                self.warnings.append({'code': 'baselineUnreadable', 'file': logical, 'detail': str(error)[:240]})
        return self.bundles[key]

    def file(self, logical):
        return next((file for root in self.roots if (file := _current_file(root, logical, self.roots))), None)

    def bundle(self, logical, assets=()):
        """The records of a bundle, or of the one that holds its assets since an update. A voice
        bundle of a language that is not installed answers with those of the installed ones."""
        key = logical.casefold()
        if key not in self.answers:
            self.answers[key] = self.find_bundle(logical, assets)
        return self.answers[key]

    def find_bundle(self, logical, assets):
        if file := self.file(logical):
            return self.read(logical, file)
        if voice := VOICE.match(logical):
            found = {}
            for _, name in _bundle_index(tuple(map(str, self.roots))).get(voice[2].casefold(), ()):
                other = logical_path(name.replace('\\', '/'))
                if VOICE.match(other) and other.casefold() not in found and (file := self.file(other)):
                    found[other.casefold()] = self.read(other, file)
            return Records([record for records in found.values() for record in records.all])
        moved = relocations(self.roots, [logical], {logical.casefold(): assets}) if assets else {}
        for target, paths in moved.values():
            if file := self.file(target):
                return self.read(target, file, [(PurePosixPath(logical).stem, paths)])
        return Records([])

    def names(self):
        """Every record of the operators and bundles the Mod's file names speak of, by target."""
        if self.named is None:
            for logical, file in current_bundles(self.roots, () if self.exact else self.ids, self.exact or self.requested):
                self.read(logical, file)
            self.named = Records([record for records in self.bundles.values() for record in records.all if not VOICE.match(record['bundle'])]).by_name
        return self.named

    def find(self, item):
        """The objects an item can stand for: one, or several nothing tells apart."""
        name, bundle = normalized(item['target']), item.get('bundle')
        if sound(item):
            name = audio.stem(name)
        if bundle:
            records = self.bundle(bundle, item.get('assets', ()))
            record = records.by_id.get((item['pathId'], item.get('type'))) if item.get('pathId') is not None else None
            # Hashed path ids are 64 bits wide. Hand-made small ones only count with the name.
            if record and (abs(item['pathId']) >= 1 << 32 or record['asset'] == item['asset']):
                return [record]
            choices = [record for record in records.by_name.get(name, ()) if (record['kind'] == 'audio') == sound(item)]
            if choices or sound(item) or item.get('bound'):
                return choices
        choices = self.names().get(name, [])
        if len(choices) > 1 and item['kind'] != 'loose':
            # A preserved skinpack/chararts path can tell the bundles of a name apart.
            scoped = [choice for choice in choices if logical_path(item['source']).casefold().endswith(choice['bundle'].casefold())]
            if len(scoped) == 1:
                choices = scoped
        return choices

    def fingerprint(self):
        """Two passes over a Mod compare against the same game files when this is the same."""
        digest = hashlib.sha256(game_version(self.roots).encode())
        for key in sorted(self.files):
            stat = self.files[key].stat()
            digest.update(f'{key}\0{stat.st_size}\0{stat.st_mtime_ns}\n'.encode())
        return digest.hexdigest()


def sound(item):
    return item['kind'] == 'audio' or bool(item.get('sound'))


def script_bytes(obj):
    script = obj.read().m_Script
    return script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)


def same_storage(item, record):
    """Whether both textures hold the same bytes: a Mod made from PC files repeats most of them."""
    a, b = item['object'].read(), record['object'].read()
    if any(getattr(a, field, None) != getattr(b, field, None) for field in ('m_Width', 'm_Height', 'm_TextureFormat', 'm_CompleteImageSize')) or not hasattr(a, 'get_image_data'):
        return False
    return bytes(a.get_image_data()) == bytes(b.get_image_data())


# How far the mean of a block may move, by its side in pixels. Nine in ten of 504 originals of the
# Android client stay within when compared with their PC counterparts (median 8, 3, 2 and 1). Four
# repainted pixels of clear contrast, or one line through a block, go beyond.
RECOMPRESSION = ((4, 16), (8, 6), (16, 3), (32, 2))


def only_recompressed(image, original):
    """Whether two pictures of one size differ by their compression alone."""
    if image.size != original.size or min(image.size) < 32:
        return False
    first, second = image.convert('RGBa'), original.convert('RGBa')
    # Clearly different pictures, the usual case, show it in a small copy.
    if max(high for _, high in ImageChops.difference(first.reduce(32), second.reduce(32)).getextrema()) > 2:
        return False
    import preview_groups
    return preview_groups._tiles(first, second, RECOMPRESSION) and preview_groups._match(image, original, False, False) in ('same', 'near')


class Examination:
    """Compares items with the game and hands on what they hold."""

    def __init__(self, baseline, write, *, changes_only=False, tolerant=False):
        """write(plan, content): called for every resource with its picture or its bytes. It returns
        fields for the plan. With changes_only a texture stored just as in the game has no content.
        tolerant: see settle."""
        self.baseline, self.write, self.changes_only, self.tolerant = baseline, write, changes_only, tolerant
        self.plans, self.warnings, self.stocked, self.seen = [], [], {}, {}
        self.near = set()

    def group(self, items):
        """Readers keep their Unity environment alive. Only siblings of one input can share a mask."""
        merged = set()
        for item in items:
            if not item.get('alphaObject'):
                continue
            choices = self.baseline.find(item)
            if len(choices) == 1 and not choices[0].get('alphaObject'):
                if choices[0].get('alphaAmbiguous'):
                    raise Reason('unclearMask', 'Current PC texture has ambiguous alpha references')
                merged.add(id(item['alphaObject']))
        for item in items:
            self.resource(item, merged)

    def warn(self, code, file, asset, **details):
        self.warnings.append({'code': code, 'file': file, 'asset': asset, **details})

    def resource(self, item, merged=()):
        choices = item.get('linked') or self.baseline.find(item)
        voice = sound(item) and VOICE.match(item.get('bundle') or '')
        current = choices[0] if len(choices) == 1 or (voice and choices) else None
        if not current and item.get('object') is not None and id(item['object']) in merged:
            return self.warn('alphaMerged', item['source'], item['asset'])
        if len(choices) > 1 and not current:
            return self.warn('ambiguousAsset', item['source'], choices[0]['target'])
        if current and current['kind'] != item['kind'] and item['kind'] != 'loose':
            current = None
        merge = bool(current and item.get('alphaObject') and not current.get('alphaObject'))
        name = current['target'] if current else item['target']
        bundle = item.get('bundle') if voice else current['bundle'] if current else item.get('bundle')
        folder = 'resources/' + hashlib.sha256(bundle.lower().encode()).hexdigest()[:16] + '/' if bundle else ''
        comparison, content, picture = 'unknown', None, None
        if item['kind'] == 'texture':
            if self.changes_only and current and not merge and same_storage(item, current):
                comparison = 'identical'
            else:
                picture = worker.texture_image(item, merge)
                if item.get('alphaResampling'):
                    self.warn('alphaResampled', item['source'], item['asset'], **item['alphaResampling'])
        elif item['kind'] == 'loose':
            picture, content = self.loose(item, name)
        elif item['kind'] == 'audio':
            content = worker.clip_data(item['object'].read())
        else:
            content = script_bytes(item['object'])
        if sound(item):
            suffix = audio.sniff(content)
            if suffix is None:
                return self.warn('unsupportedSound', item['source'], item['asset'])
            name = PurePosixPath(name).stem + suffix
        if picture is not None:
            pictures.checked_size(*picture.size)
        renamed = audio.stem(name.casefold()) != audio.stem(item['target'].casefold()) if sound(item) else name != item['target']
        signature = None
        if comparison != 'identical':
            comparison, signature = self.compare(item, current, choices, name, picture, content)
        relative = folder + worker.safe_name(name)
        key = relative.casefold()
        if key in self.seen:
            if self.seen[key] != signature:
                raise Reason('conflict', 'Conflicting output resource: ' + relative, file=item['source'])
            return None
        self.seen[key] = signature
        if comparison == 'near':
            comparison = 'different'
            self.near.add(key)
        elif comparison == 'different' and stock.matches(logical_path(bundle), name, signature):
            self.stocked[key] = True
        plan = {'id': hashlib.sha256(key.encode('utf-8')).hexdigest()[:24], 'source': item['source'], 'asset': item['asset'], 'target': relative,
                'resource': name, 'bundle': bundle, 'matched': current is not None, 'changed': renamed, 'comparison': comparison,
                'sha256': signature, 'extraTexture': '__texture_' in name}
        if current and current.get('pathId') is not None:
            plan.update(pathId=str(item['pathId'] if voice and item.get('pathId') is not None else current['pathId']), type=current['type'], name=current['asset'])
        elif item.get('pathId') is not None:
            plan.update(pathId=str(item['pathId']), type=item['type'], name=item['asset'])
        if merge:
            plan['alphaMergedFrom'] = worker.object_name(item['alphaObject'])
        if item.get('alphaResampling'):
            plan['alphaResampling'] = item['alphaResampling']
        if current and current.get('appearanceAliases'):
            plan['appearanceAliases'] = current['appearanceAliases']
        plan.update(self.write(plan, picture if picture is not None else content) or {})
        self.plans.append(plan)
        return plan

    def loose(self, item, name):
        """A file as it is. Only pictures of another format, or with a mask to merge, become new ones."""
        file = item['file']
        if item.get('mergeMask'):
            mask, inferred = item['mergeMask']
            picture = read_rgba(file)
            if use_mask(picture, inferred):
                picture.putalpha(scaled(read_rgba(mask).getchannel('R'), picture.size))
            self.warn('alphaMerged', mask.name, name)
            return picture, None
        if file.suffix.lower() in pictures.OTHER_FORMATS:
            return pictures.read_picture(file), None
        content = file.read_bytes()
        if file.suffix.lower() == '.png':
            if not content.startswith(b'\x89PNG'):
                return pictures.read_picture(file), None  # Another format under the name of a PNG.
            with Image.open(file) as image:
                image.verify()
        return None, content

    def compare(self, item, current, choices, name, picture, content):
        """How it differs from the game, and a digest of what it holds."""
        if current and current['kind'] == 'texture' and (picture is not None or name.lower().endswith('.png')):
            if picture is None:
                picture = read_rgba(item['file'])
            data = current['object'].read()
            size = data.m_Width, data.m_Height
            if picture.size != size:
                self.warn('dimensionsChanged', name, f'{picture.width}×{picture.height} → {size[0]}×{size[1]}')
            signature = stock.pixels(picture)
            if picture.size != size:
                return 'different', signature
            # A picture that brings its own transparency stands for the game's colour and mask.
            split = (current.get('alphaObject') is not None and not current.get('alphaAmbiguous') and current.get('alphaTransformCompatible', True)
                     and not item.get('alphaObject') and picture.getchannel('A').getextrema()[0] < 253)
            original = worker.texture_image(current, True) if split else worker.texture_picture(data).convert('RGBA')
            if signature == stock.pixels(original):
                return 'identical', signature
            mask = current.get('alphaObject')
            near = self.tolerant and mask is None and not item.get('mergeMask') and only_recompressed(picture, original)
            return 'near' if near else 'different', signature
        if picture is not None:
            return 'unknown', stock.pixels(picture)
        signature = hashlib.sha256(content).hexdigest()
        if not current:
            return 'unknown', signature
        if current['kind'] == 'audio':
            same = any(worker.clip_data(choice['object'].read()) == content for choice in choices)
        else:
            same = script_bytes(current['object']) == content
        return 'identical' if same else 'different', signature

    def settle(self):
        """Files identical parts as such: with the Android original, and those that only went through
        another compression as long as the Mod changes something else. A part counts as a whole."""
        stock.classify(self.plans, self.stocked)
        # Without a real change elsewhere the small one may be what the Mod is about.
        def close(plan):
            return plan['comparison'] == 'identical' or plan['target'].casefold() in self.near or plan['target'].casefold() in self.stocked
        parts = {}
        for plan in self.plans:
            if plan.get('bundle'):
                parts.setdefault((plan['bundle'], stock.part(plan)), []).append(plan)
        if not self.near or all(close(plan) for plan in self.plans if plan['matched']):
            return
        for plans in parts.values():
            if all(map(close, plans)):
                for plan in plans:
                    if plan['comparison'] != 'identical':
                        plan.update(comparison='identical', recompressed=True)


def loose_items(root, files, bindings):
    """Items for loose files, and the ones nothing takes."""
    items, refused = [], []
    for file in files:
        suffix = file.suffix.lower()
        source = file.relative_to(root).as_posix()
        if suffix not in RESOURCES and suffix not in pictures.OTHER_FORMATS:
            refused.append(source)
            continue
        binding = bindings.get(file, {})
        target = binding.get('target', file.name)
        if suffix in pictures.OTHER_FORMATS and not target.lower().endswith('.png'):
            target = PurePosixPath(target).stem + '.png'
        item = {'target': target, 'bundle': binding.get('bundle'), 'bound': bool(binding.get('bundle')), 'kind': 'loose', 'file': file, 'source': source,
                'asset': file.name, 'assets': binding.get('assets', ())}
        if binding.get('pathId') is not None:
            item.update(pathId=int(binding['pathId']), type=binding.get('type'), asset=binding.get('name') or file.name)
        items.append(item)
    return items, refused


def pair_masks(items, baseline):
    """The companions a launch would find. For a game without the mask one RGBA picture is written."""
    consumed = set()
    loose = {item['file']: item for item in items}
    pairs = companions([dict(item, key=normalized(item['target'])) for item in items])
    for colour, (mask, inferred) in pairs.items():
        choices = baseline.find(loose[colour])
        if len(choices) != 1 or baseline.find(loose[mask]) or choices[0].get('alphaAmbiguous'):
            continue
        alpha = choices[0].get('alphaObject')
        if alpha is None:
            loose[colour]['mergeMask'] = (mask, inferred)
            consumed.add(mask)
        else:
            linked = [record for records in baseline.bundles.values() for record in records.all if record['object'] is alpha]
            if len(linked) == 1:
                loose[mask]['linked'] = linked
    for item in items:
        bundle = (item.get('bundle') or '').lower()
        if (bundle and not baseline.find(item)
                and stock_effect(bundle, normalized(item['target']), lambda: hashlib.sha256(item['file'].read_bytes()).hexdigest())
                and any(other.get('bundle') == item['bundle'] and normalized(other['target']) == Path(bundle).stem + '__texture_bg.png'
                        and len(baseline.find(other)) == 1 for other in items)):
            consumed.add(item['file'])
    return [item for item in items if item['file'] not in consumed]


def bind_sounds(root, items, baseline, ids):
    """Recordings name their place by folders, a mod.ini or the clip: voice_cn/char_x/CN_001.wav,
    or 001.wav beside a mod.ini with the operator and the language."""
    described = {}
    assets = None
    for item in items:
        if PurePosixPath(item['target']).suffix.lower() not in SOUNDS:
            continue
        item['sound'] = True
        if item.get('bundle'):
            continue
        folder = item['file'].parent
        operator = language = None
        while True:
            if folder not in described:
                ini = next((entry for entry in folder.glob('*.ini') if entry.name.lower() == 'mod.ini'), None)
                text = ini.read_text('utf-8-sig', 'replace') if ini else ''
                found = [re.search(rf'(?im)^\s*{key}\s*=\s*({value})', text) for key, value in (('character', r'char_[0-9]+_[0-9a-z_]+'), ('voice_group', r'[0-9a-z_]+'))]
                described[folder] = [match and match[1].lower() for match in found]
            operator, language = operator or described[folder][0], language or described[folder][1]
            named = CHARACTER.search(folder.name)
            operator = operator or (named and folder.name.lower() if folder != root and named else None)
            language = language or (LANGUAGES.get(folder.name.lower()) if folder != root else None)
            if folder == root:
                break
            folder = folder.parent
        operator = operator or (next(iter(ids)) if len(ids) == 1 else None)
        stem = PurePosixPath(item['target']).stem
        line = re.fullmatch(r'(?:([a-z_]+?)_)?(\d{1,3})', stem, re.I)
        if operator and line:
            item['bundle'] = f'audio/sound_beta_2/{language or "voice_cn"}/{operator}.ab'
            if not line[1]:
                item['target'] = f'CN_{int(line[2]):03d}' + PurePosixPath(item['target']).suffix
            continue
        # Music and effects: the asset of that name says which bundle holds the clip.
        if assets is None:
            assets = {}
            for logical, paths in (bundle_assets(baseline.roots) or {}).values():
                if logical.lower().startswith('audio/') and not VOICE.match(logical):
                    for path in paths:
                        assets.setdefault(PurePosixPath(path).stem.casefold(), set()).add(logical)
        homes = assets.get(stem.casefold(), ())
        if len(homes) == 1:
            item['bundle'] = next(iter(homes))
    return items


def bundle_items(source, records, logical, assets):
    return [dict(record, source=source, bundle=logical, assets=assets) for record in records if not record.get('earlierName')]


class Folder:
    """Where the resources of one input go, with the document that binds them."""

    def __init__(self, root):
        self.root, self.files = root, {}

    def write(self, plan, content):
        if plan['comparison'] == 'identical':
            return None
        data = pictures.png_bytes(content) if isinstance(content, Image.Image) else content
        file = self.root / plan['target']
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        self.files[plan['id']] = file
        return {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}

    def finish(self, plans, assets, keep):
        """Takes back what turned out not to be kept and writes the bindings."""
        rows = []
        for plan in plans:
            file = self.files.get(plan['id'])
            if file and not keep(plan):
                file.unlink()
                del self.files[plan['id']]
            elif file and plan['bundle']:
                rows.append(binding_row(plan))
        for folder in sorted((path for path in self.root.rglob('*') if path.is_dir()), reverse=True):
            if not any(folder.iterdir()):
                folder.rmdir()
        write_bindings(self.root, rows, assets)
        return len(self.files)


def binding_row(plan):
    row = {'file': plan['target'], 'bundle': plan['bundle'], 'target': plan['resource']}
    row.update({key: plan[key] for key in ('pathId', 'type', 'name', 'appearanceAliases') if plan.get(key)})
    if plan.get('alphaMergedFrom'):
        row['alpha'] = True
    return row


def write_bindings(folder, rows, assets):
    if not rows:
        return
    document = {'schemaVersion': 1, 'resources': rows}
    wanted = {row['bundle'].casefold() for row in rows}
    held = {bundle: paths for bundle, paths in sorted(assets.items()) if bundle.casefold() in wanted}
    if held:
        document['bundleAssets'] = held
    (folder / RESOURCE_MANIFEST).write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding='utf-8')


def bound_assets(roots, plans, inherited=()):
    """The assets each bundle holds now: they find it again if an update moves them."""
    known = (bundle_assets(roots) if roots else None) or {}
    found = {}
    for plan in plans:
        if bundle := plan.get('bundle'):
            if bundle.casefold() in known:
                found[known[bundle.casefold()][0]] = known[bundle.casefold()][1]
            elif bundle in inherited:
                found[bundle] = inherited[bundle]
    return found


def checked_output(request, root):
    output = Path(request['output']).resolve()
    if output.exists() or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('Output must be a new, separate directory')
    if request.get('gamePath') and output.is_relative_to(Path(request['gamePath']).resolve().parent):
        raise ValueError('Game directory is read-only')
    return output


def object_values(examination, folder, source, logical, env):
    """What the Mod changes beside pictures, models and sounds: sizes, places, switches."""
    original = examination.baseline.envs.get(logical.casefold())
    if original is None:
        return
    import object_patch
    values = object_patch.collect(env, original)
    if not values:
        return
    name = PurePosixPath(logical).stem + '.objects.json'
    data = json.dumps(values, ensure_ascii=False, separators=(',', ':')).encode()
    target = 'resources/' + hashlib.sha256(logical.lower().encode()).hexdigest()[:16] + '/' + worker.safe_name(name)
    plan = {'id': hashlib.sha256(target.casefold().encode()).hexdigest()[:24], 'source': source, 'asset': name, 'target': target, 'resource': name, 'bundle': logical,
            'matched': True, 'changed': False, 'comparison': 'different', 'extraTexture': False, 'objects': len(values.get('objects', ()))}
    plan.update(folder.write(plan, data))
    examination.plans.append(plan)


def convert_bundle(baseline, folder, source, records, skipped, platforms, env):
    if not env.assets:
        raise Reason('badBundle', 'Not a readable bundle')
    logical, assets = identity(env)
    examination = Examination(baseline, folder.write, changes_only=True, tolerant=any(platform not in (5, 19) for platform in platforms))
    items = bundle_items(source, records, logical, assets)
    examination.group(items)
    examination.settle()
    if logical and baseline.file(logical):
        object_values(examination, folder, source, logical, env)
    def keep(plan):
        # A sound needs no counterpart: another language of it may be the installed one.
        return plan['comparison'] != 'identical' and (plan['matched'] or plan.get('type') == 'AudioClip') and bool(plan['bundle'])
    written = folder.finish(examination.plans, bound_assets(baseline.roots, examination.plans, {logical: assets}), keep)
    # Objects that share a name are bound by their path id. Only those without a counterpart are lost.
    lost = {plan['asset'] for plan in examination.plans if not plan['matched'] and '__id_' in plan['resource']}
    warnings = [{**row, 'file': source} for row in skipped if row['code'] not in ('ambiguousAsset', 'ambiguousSpine') or row['asset'] in lost]
    unmatched = sum(not plan['matched'] and not keep(plan) for plan in examination.plans)
    status = 'changed' if written else 'unmatched' if unmatched or not examination.plans else 'identical'
    return {'kind': 'bundle', 'status': status, 'platforms': platforms, 'written': written, 'unmatched': unmatched,
            'bundles': sorted({plan['bundle'] for plan in examination.plans if plan['bundle'] and plan['id'] in folder.files}) or ([logical] if logical else []),
            'plans': examination.plans, 'warnings': warnings + examination.warnings}


def convert_loose(baseline, folder, root, files, bindings, ids):
    items, refused = loose_items(root, [file for file in files if file.suffix.lower() not in ('.txt', '.ini')], bindings)
    items = [item for item in items if PurePosixPath(item['target']).suffix.lower() != '.json' or item['bundle'] or worker.CHARACTER.search(item['target'])]
    items = pair_masks(bind_sounds(root, items, baseline, ids), baseline)
    # A loose Mod is taken as its author made it, files that equal the game's included.
    def write(plan, content):
        return folder.write({**plan, 'comparison': 'different'}, content)
    examination = Examination(baseline, write)
    for item in items:
        try:
            examination.resource(item)
        except DAMAGE as error:
            raise Reason(code_of(error, 'badSound' if sound(item) else 'badPicture' if item['kind'] == 'loose' else 'failed'), text(error), file=item['source']) from error
    examination.settle()
    inherited = {item['bundle']: item['assets'] for item in items if item.get('bundle') and item['assets']}
    written = folder.finish(examination.plans, bound_assets(baseline.roots, examination.plans, inherited), lambda plan: True)
    same = examination.plans and all(plan['comparison'] == 'identical' for plan in examination.plans)
    return {'kind': 'loose', 'status': 'identical' if same else 'changed' if written else 'unmatched', 'platforms': [], 'written': written,
            'unmatched': sum(not plan['matched'] for plan in examination.plans), 'bundles': sorted({plan['bundle'] for plan in examination.plans if plan['bundle']}),
            'plans': examination.plans, 'warnings': [{'code': 'unsupportedFile', 'file': source} for source in refused] + examination.warnings}


def package(request, root):
    """The files of a Mod by what they are, with the bindings it brings."""
    if root.is_file():
        return root.parent, [root] if is_bundle(root) else [], [root] if root.suffix.lower() == '.emip' else [], [] if is_bundle(root) else [root], {}
    manifests = []
    files = worker.source_files(root, manifests=manifests)
    bindings = read_bindings(root, known=set(files), manifests=manifests, managed=request if 'bindings' in request else None, include_aliases=True)
    raw = [file for file in files if is_bundle(file)]
    edits = [file for file in files if file.suffix.lower() == '.emip']
    taken = {*raw, *edits}
    return root, raw, edits, [file for file in files if file not in taken], bindings


def operator_ids(request, files, bindings):
    ids = {match.lower() for file in files for match in CHARACTER.findall(file.name)}
    ids.update(character_hints(request))
    ids.update(match.lower() for binding in bindings.values() for match in CHARACTER.findall(binding['bundle']))
    return ids


def opened(file, **more):
    try:
        return worker.bundle_records(file, return_env=True, **more)
    except MemoryError:
        raise
    except Exception as error:
        raise Reason(code_of(error, 'badBundle'), text(error)) from error


def convert(request):
    root, raw, edits, loose, bindings = package(request, Path(request['source']).resolve(strict=True))
    output = checked_output(request, Path(request['source']).resolve())
    roots = game_roots(request.get('gamePath'))
    if len(raw) + len(edits) > MAX_INPUTS:
        raise ValueError('Too many bundles in one Mod')
    output.mkdir(parents=True)
    inputs = []
    total = len(raw) + len(edits) + bool(loose and not raw and not edits)

    def add(source, make, otherwise='failed'):
        folder = Folder(output / str(len(inputs)))
        try:
            result = make(folder)
        except Exception as error:
            result = {'status': 'unreadable', 'written': 0, 'unmatched': 0, 'bundles': [], 'plans': [], 'warnings': [], **worker.failure(error)}
            del result['success']
            result.setdefault('code', otherwise)
        inputs.append({'folder': folder.root.name, 'source': source, **result})
        worker.progress('convert', len(inputs), max(total, len(inputs)))

    def baseline(*files):
        return Baseline(roots, operator_ids(request, files, {}), [file.relative_to(root).as_posix() for file in files])

    for file in raw:
        def make(folder, file=file):
            records, skipped, platforms, env = opened(file)
            return convert_bundle(baseline(file), folder, file.relative_to(root).as_posix(), records, skipped, platforms, env)
        add(file.relative_to(root).as_posix(), make)
    for file in edits:
        import emip
        name = file.relative_to(root).as_posix()
        try:
            packages = list(emip.edited_bundles(file, roots))
        except Exception as error:
            packages = []
            add(name, lambda folder, error=error: (_ for _ in ()).throw(error), 'badBundle')
        for logical, data in packages:
            def make(folder, logical=logical, data=data):
                records, skipped, platforms, env = opened(Path(PurePosixPath(logical).name), data=data)
                return {**convert_bundle(baseline(file), folder, name, records, skipped, platforms, env), 'kind': 'emip'}
            add(name, make)
    beside = []
    if raw or edits:
        # A picture beside a bundle is its preview as often as a resource. The bundle decides.
        beside = [{'code': 'bundleCompanion', 'file': file.relative_to(root).as_posix()} for file in loose]
    elif loose:
        ids = operator_ids(request, loose, bindings)
        wanted = [file.relative_to(root).as_posix() for file in loose] + [binding['bundle'] for binding in bindings.values()]
        add('', lambda folder: convert_loose(Baseline(roots, ids, wanted), folder, root, loose, bindings, ids))
    if not inputs:
        raise ValueError('No supported resources found')
    return {'success': True, 'gameVersion': game_version(roots), 'inputs': inputs, 'warnings': beside, 'written': sum(item['written'] for item in inputs)}


# ---- The plan first, the chosen resources in a second request

def checked_selection(request, plans, required):
    selection = request.get('selectedIds')
    if required and selection is None:
        raise ValueError('Select the resources to include from this bundle')
    if selection is not None and (not isinstance(selection, list) or any(not isinstance(value, str) for value in selection)):
        raise ValueError('Invalid resource selection')
    known = {plan['id'] for plan in plans}
    chosen = set(selection) if selection is not None else known
    if not chosen or not chosen.issubset(known):
        raise ValueError('Resource selection is empty or no longer matches the analysis')
    return chosen


def analyse(request):
    root = Path(request['source']).resolve(strict=True)
    roots = game_roots(request.get('gamePath'))
    output = checked_output(request, root) if request.get('output') else None
    managed = 'bindings' in request
    root, raw, edits, loose, bindings = package(request, root)
    ids = operator_ids(request, [*raw, *loose], bindings)
    if (len(ids) > 40 and request.get('baselineBundles') is None) or len(raw) > 100:
        raise ValueError('Process one character Mod at a time')
    exact = request.get('baselineBundles')
    if exact is not None:
        if not isinstance(exact, list) or not exact or len(exact) > 100 or any(not isinstance(value, str) or not value.lower().endswith('.ab') for value in exact):
            raise ValueError('Invalid current PC bundle selection')
        exact = [relative_path(value) for value in exact]
    baseline = Baseline(roots, ids, [file.relative_to(root).as_posix() for file in [*raw, *loose]] + [item['bundle'] for item in bindings.values()], exact)
    selection = request.get('selectedIds')
    wanted = set(selection) if isinstance(selection, list) and all(isinstance(value, str) for value in selection) else None
    contents = {}

    def write(plan, content):
        if output and (wanted is None or plan['id'] in wanted):
            contents[plan['id']] = pictures.png_bytes(content) if isinstance(content, Image.Image) else content

    examination = Examination(baseline, write)
    platforms, warnings, inherited = set(), [], {}
    if raw:
        warnings.append({'code': 'resourceOnly'})
        warnings += [{'code': 'bundleCompanion', 'file': file.relative_to(root).as_posix()} for file in [*loose, *edits]]
        for file in raw:
            source = file.relative_to(root).as_posix()
            records, skipped, targets, env = worker.bundle_records(file, return_env=True)
            platforms.update(targets)
            logical, assets = identity(env)
            examination.group(bundle_items(source, records, logical, assets))
            lost = {plan['asset'] for plan in examination.plans if not plan['matched'] and '__id_' in plan['resource']}
            warnings += [row for row in skipped if row['code'] not in ('ambiguousAsset', 'ambiguousSpine') or row['asset'] in lost]
            del records, env
    else:
        items, refused = loose_items(root, [*loose, *edits], bindings)
        warnings += [{'code': 'unsupportedFile', 'file': source} for source in refused]
        items = bind_sounds(root, items, baseline, ids)
        inherited = {item['bundle']: item['assets'] for item in items if item.get('bundle') and item['assets']}
        aliases = {file.relative_to(root).as_posix(): binding['appearanceAliases'] for file, binding in bindings.items() if binding.get('appearanceAliases')}
        for item in pair_masks(items, baseline) if roots else items:
            examination.resource(item)
        for plan in examination.plans:
            if not plan.get('appearanceAliases') and plan['source'] in aliases:
                plan['appearanceAliases'] = aliases[plan['source']]
    examination.settle()
    plans = examination.plans
    warnings = baseline.warnings + warnings + examination.warnings
    if not plans:
        raise ValueError('No supported resource bindings found')
    if not roots:
        warnings.append({'code': 'noBaseline'})
    elif any(not plan['matched'] and CHARACTER.search(plan['target']) for plan in plans):
        warnings.append({'code': 'unmatched'})
    chosen = set()
    if output:
        chosen = checked_selection(request, plans, bool(raw))
        output.mkdir(parents=True)
        kept = [plan for plan in plans if plan['id'] in chosen]
        for plan in kept:
            file = output / plan['target']
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(contents[plan['id']])
        write_bindings(output, [binding_row(plan) for plan in kept if plan['bundle']], bound_assets(roots, kept, inherited))
    return {'success': True, **({'managedBindingsVersion': 1} if managed else {}), 'kind': 'bundle' if raw else 'm4a', 'platforms': sorted(platforms), 'plans': plans,
            'warnings': warnings, 'matched': sum(plan['matched'] for plan in plans), 'renamed': sum(plan['changed'] for plan in plans), 'written': len(chosen),
            'baselineCount': sum(len(records.all) for records in baseline.bundles.values()), 'baselineFingerprint': baseline.fingerprint()}
