"""Makes one bundle: the game's original with a Mod's textures, skeletons, sounds and values in it.

Every object that is not replaced stays byte for byte as it is, and so does every path id."""
import contextlib
import gc
import hashlib
import io
import json
import re
from collections import Counter
from pathlib import Path

import lz4.block
import UnityPy
from PIL import Image
from UnityPy.enums import CompressionFlags
from UnityPy.helpers import CompressionHelper

import audio
import hd
import object_patch
import spine
import sprites
import textures
from errors import DAMAGE, BadInput, Failure, Reason, code_of, reading, text
from quality import has_straight_alpha, page_enabled
from streams import Streams
from texture_pairs import scaled, use_mask
from texture_store import TextureStore
from worker import bundle_records, clip_data, texture_picture

MAX_PIXELS = 64 * 1024 * 1024

# UnityPy compresses with the slowest level of LZ4, which took more than half of every build for a
# result a tenth smaller. The game reads both alike.
CompressionHelper.COMPRESSION_MAP[CompressionFlags.LZ4] = lambda data: lz4.block.compress(data, store_size=False)


def contents(file, digest):
    """The bytes the build was planned with. The library is read directly, so a file can change."""
    try:
        data = Path(file).read_bytes()
    except OSError as error:
        raise Failure('inputChanged', f'A Mod file cannot be read any more: {Path(file).name}') from error
    if hashlib.sha256(data).hexdigest() != digest:
        raise Failure('inputChanged', f'A Mod file changed during preparation: {Path(file).name}')
    return data


def load_picture(file, digest):
    data, name = contents(file, digest), Path(file).name
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise Reason('pictureTooLarge', f'{image.width}x{image.height} pixels', name)
            return image.convert('RGBA')
    except Image.DecompressionBombError as error:
        raise Reason('pictureTooLarge', text(error), name) from error
    except DAMAGE as error:
        raise Reason(code_of(error, 'badPicture'), text(error), name) from error


def identity(obj):
    return obj.assets_file.name, obj.path_id


def script_bytes(data):
    script = data.m_Script
    return script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)


def on_frame(image, frame):
    """A picture of another shape than its sprite, on a clear canvas of the sprite's shape. Stretching
    it to the rectangle would distort it. Figures stand on the lower edge."""
    width, height = image.size
    ratio = frame[0] / frame[1]
    if abs(width - height * ratio) <= max(2, width * .01):
        return image
    size = (round(max(width, height * ratio)), round(max(height, width / ratio)))
    canvas = Image.new('RGBA', size)
    canvas.paste(image, ((size[0] - width) // 2, size[1] - height))
    return canvas


# What a file is when nothing more is known than that it cannot be used.
KINDS = {'texture': 'badPicture', 'spine': 'badSkeleton', 'audio': 'badSound', 'objects': 'badValues'}


class Original:
    """An original opened for changes."""
    def __init__(self, file, relative, aliases=()):
        self.relative = relative
        with reading(relative):
            self.records, _, self.platforms, self.env = bundle_records(Path(file), return_env=True, aliases=aliases)
            if len(self.env.files) != 1:
                raise ValueError('Unexpected bundle root layout')
        self.bundle = next(iter(self.env.files.values()))
        self.by_target = {record['target']: record for record in self.records}
        self.labels = {identity(record['object']): record['target'] for record in self.records}
        self._sprites, self.trees = None, {}

    def read(self, obj):
        """An object of the original. A Mod is not to blame for one that cannot be read."""
        with reading(self.relative):
            return obj.read()

    def sprites(self, texture):
        """The sprites that show a texture, with their values."""
        if self._sprites is None:
            self._sprites = {}
            for obj in self.env.objects:
                if obj.type.name == 'Sprite':
                    with reading(self.relative):
                        tree = self.trees.get(identity(obj)) or obj.read_typetree()
                    pointer = tree['m_RD']['texture']
                    if pointer['m_FileID'] == 0 and pointer['m_PathID']:
                        self._sprites.setdefault((obj.assets_file.name, pointer['m_PathID']), []).append((obj, tree))
        return self._sprites.get(identity(texture), [])


class Pages:
    """The enlarged pages of one bundle: from the store, from an earlier bundle, or missing."""
    def __init__(self, task):
        self.mode, self.rule, self.relative = task['mode'], task['rule'], task['relative']
        self.store = TextureStore(task.get('runtime'))
        self.donors, self.opened = task.get('donors', []), {}
        self.rows, self.earlier = [], {}
        for files, digest, _, pictures in self.donors:
            for recipe, *facts in pictures:
                # The newest comes first. One that still has the plain picture is worth more.
                if recipe not in self.earlier or facts[-1] and not self.earlier[recipe][-1]:
                    self.earlier[recipe] = files, digest, *facts

    def _textures(self, files, digest):
        """The textures of an earlier bundle, from the file that still is that bundle. Its place may
        hold another one by now, with other pictures under the same path ids."""
        if digest not in self.opened:
            self.opened[digest] = {}
            for file in files:
                try:
                    data = Path(file).read_bytes()
                except OSError:
                    continue
                if hashlib.sha256(data).hexdigest() == digest:
                    self.opened[digest] = {obj.path_id: obj for obj in UnityPy.load(data).objects if obj.type.name == 'Texture2D'}
                    break
        return self.opened[digest]

    def _donor(self, wanted, field):
        for files, digest, rows, _ in self.donors:
            for row in rows:
                if row.get('have') and row[field] == wanted and (found := self._blocks(files, digest, row['pathIds'])):
                    return found, row['have']
        return None, None

    def _blocks(self, files, digest, path_ids, size=None):
        """These textures of an earlier bundle. `size`: of the picture, without what was added to its sides."""
        try:
            found = []
            for path_id in path_ids:
                data = self._textures(files, digest)[int(path_id)].read()
                found.append(textures.Blocks(data.m_Width, data.m_Height, data.m_MipCount, textures.stored(data), size or (data.m_Width, data.m_Height), int(data.m_TextureFormat)))
            return found
        except (OSError, ValueError, KeyError, AttributeError):
            return None

    def plain(self, recipe):
        """The textures an earlier bundle has for the same picture, as it is, or None."""
        if recipe not in self.earlier:
            return None
        files, digest, path_ids, _, size, _, _, plain = self.earlier[recipe]
        return self._blocks(files, digest, path_ids, tuple(size)) if plain else None

    def find(self, target, role, size, objects, digests, source, only_ready=False):
        """The textures of an enlarged page, or None. Notes what a later run has to make."""
        if self.mode == 'off' or role is None or hd.target_size(size) is None:
            return None
        split = len(objects) > 1
        key = hd.key_of(role, self.mode, size, *digests, split=split)
        given = hd.input_of(role, size, *digests, split=split)
        found, have = self.store.get(key), key
        if found is None:
            found, have = self._donor(key, 'have')
        if found is None:
            # An earlier choice of quality is better than the plain picture until the new one is there.
            found, have = self._donor(given, 'input')
        if found is not None and len(found) != len(objects):
            found = have = None
        to = hd.target_size(size)
        self.rows.append({'target': target, 'pathIds': [str(obj.path_id) for obj in objects], 'key': key, 'have': have, 'input': given, 'role': role,
                          'width': size[0], 'height': size[1], 'toWidth': to[0], 'toHeight': to[1], 'digests': list(digests), 'split': split, 'source': source})
        return found


class Writer:
    def __init__(self, task):
        self.task, self.relative, self.rule = task, task['relative'], task['rule']
        self.original = Original(task['original'], self.relative, [(stem, frozenset(paths)) for stem, paths in task['aliases']])
        if any(platform not in (5, 19) for platform in self.original.platforms):
            raise ValueError('The selected game has non-Windows bundle resources')
        self.streams, self.pages = Streams(self.original.bundle), Pages(task)
        self.workers = task.get('threads', 1)
        self.expected, self.changed, self.enlarged = {}, [], 0
        # Of each picture what it was made into, and the skeletons that were read to the end.
        self.pictures, self.whole = [], []
        self.atlases = {}

    # Models: a page counts in the atlas's units, so only a page whose atlas names its size may grow.
    def atlas_of(self, target):
        """(text of the atlas that will be in the bundle, number of the page), or (None, 0)."""
        name = re.sub(r'\[alpha\]$', '', target[:-4])
        page = re.search(r'__page(\d+)$', name)
        stem, number = (name[:page.start()], int(page[1]) - 1) if page else (name, 0)
        record = self.original.by_target.get(stem + '.atlas')
        if record is None:
            return None, 0
        if stem not in self.atlases:
            winner = self.winners.get(identity(record['object']))
            raw = contents(winner['file'], winner['digest']) if winner else script_bytes(self.original.read(record['object']))
            self.atlases[stem] = raw.decode('utf-8-sig', 'replace'), ({'file': winner['file']} if winner else {'game': self.relative, 'pathId': str(record['object'].path_id)})
        return self.atlases[stem], number

    def role(self, record, frame):
        """(what a page is, digest of the atlas areas, where the atlas is) as far as it may grow."""
        target = record['target']
        role = hd.role_of(self.relative, target)
        if role is None or not page_enabled(self.rule, target) or record.get('alphaAmbiguous') or not record.get('alphaTransformCompatible', True):
            return None, None, {}
        if role not in hd.MODELS:
            return (role if frame else None), None, {}
        found, number = self.atlas_of(target)
        if not found:
            return None, None, {}
        text, place = found
        try:
            page = spine.read_atlas(text)['pages'][number]
        except (ValueError, IndexError):
            return None, None, {}
        if not page.get('width', 0) > 0 or not page.get('height', 0) > 0:
            return None, None, {}
        return role, hd.digest_of(hd.regions_of(text, number)), {'atlas': place, 'page': number}

    def put(self, obj, blocks, target):
        oid = identity(obj)
        if oid in self.expected:
            raise Reason('unclearMask', 'Conflicting separate alpha for ' + target)
        textures.write(self.original.read(obj), blocks, self.streams)
        self.expected[oid] = hashlib.sha256(blocks.data).digest()
        self.changed.append(target)

    def covers(self, obj, before, size):
        """What a picture of `size` stands for, by the first sprite that shows all of the texture."""
        return next((found for _, tree in self.original.sprites(obj) if (found := sprites.covers(tree, before, size))), (None, None, True))

    def show(self, obj, blocks, before, size):
        """Has the sprites of a replaced texture show all of it. `size`: of the Mod's picture."""
        for sprite, tree in self.original.sprites(obj):
            found = sprites.covers(tree, before, size)
            if found:
                sprites.show_whole(tree, blocks.picture[0] / found[1][0], found[2])
            elif blocks.size != before:
                sprites.scale_only(tree, blocks.width / before[0])
            else:
                continue
            sprite.save_typetree(tree)
            self.expected[identity(sprite)] = None

    def recipe(self, record, item, explicit):
        """What decides how a picture is stored, known without opening it."""
        pair = item.get('mask')
        values = [one['digest'] for one in self.task['items'] if one['kind'] == 'objects']
        parts = [textures.ENCODER, self.task['originalHash'], self.task['aliases'], values, record['target'], explicit, item['digest'], pair and [pair['digest'], pair['inferred']]]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]

    def look(self, record, item, explicit, before):
        """(the textures to write, size of the file, whether it went on a canvas, whether its mask is
        used, the picture, its separate coverage)"""
        obj, mask, pair, cover, masked = record['object'], record.get('alphaObject'), item.get('mask'), None, False
        image = load_picture(item['file'], item['digest'])
        own = image.size
        if record.get('alphaAmbiguous'):
            # A shared material may also be used without a mask. Never invent a channel conversion.
            if pair and not explicit:
                raise Reason('unclearMask', 'Ambiguous separate alpha for ' + record['target'])
            mask = None
        elif pair and use_mask(image, pair['inferred']):
            cover, masked = load_picture(pair['file'], pair['digest']), True
            if mask is None:
                image, cover = hd.with_mask(image, cover), None
        elif mask is not None and not explicit:
            if not record.get('alphaTransformCompatible', True):
                raise Reason('unclearMask', 'Separate alpha uses different UV transforms for ' + record['target'])
            cover = Image.merge('RGBA', (*[image.getchannel('A')] * 3, Image.new('L', image.size, 255)))
        if explicit:
            # The mask of the game is replaced by a file of its own.
            mask = None
        frame, _, margin = self.covers(obj, before, own)
        shaped = on_frame(image, frame) if frame and mask is None and not margin else image
        return [obj] if mask is None else [obj, mask], own, shaped is not image, masked, shaped, cover

    def picture(self, record, item):
        """A Mod's picture in place of a texture, with its separate coverage when either side has one."""
        obj, mask = record['object'], record.get('alphaObject')
        data = self.original.read(obj)
        before = data.m_Width, data.m_Height
        if mask is not None:
            explicit = identity(mask) in self.winners
        else:
            # The game leaves open where the coverage goes, but this Mod replaces the mask by a file of its own as well.
            pair = item.get('mask') if record.get('alphaAmbiguous') else None
            explicit = pair is not None and any(one['file'] == pair['file'] for one in self.winners.values())
        recipe, looked = self.recipe(record, item, explicit), None
        known = self.pages.earlier.get(recipe)
        if known:
            # An earlier bundle was made from the same picture. It need not be opened to know its place.
            objects, own, size, shaped, masked = [obj, mask][:len(known[2])], tuple(known[3]), tuple(known[4]), known[5], known[6]
        else:
            objects, own, shaped, masked, *looked = self.look(record, item, explicit, before)
            size = looked[0].size
        frame = self.covers(obj, before, own)[0]
        digest, source = item['digest'], {'file': item['file']}
        if shaped:
            sides = [round(side) for side in frame]
            digest, source['frame'] = f'{digest}@{sides[0]}x{sides[1]}', sides
        if masked:
            source['mask'] = item['mask']['file']
        role, areas, atlas = (None, None, {}) if explicit else self.role(record, frame)
        found = self.pages.find(record['target'], role, size, objects, (digest, item['mask']['digest'] if masked else None, areas), {**source, **atlas})
        plain = found is None
        if plain:
            found = self.pages.plain(recipe)
        else:
            self.enlarged += len(found)
        if found is None:
            image, cover = looked or self.look(record, item, explicit, before)[4:]
            found = [self.plain(image, frame is not None)]
            if len(objects) > 1:
                # Both are looked up at the same places, so both get the same padding.
                found.append(self.plain(cover, frame is not None and cover.size == image.size))
        for one, blocks in zip(objects, found):
            self.put(one, blocks, self.original.labels.get(identity(one), record['target']))
        self.show(obj, found[0], before, own)
        self.pictures.append([recipe, [str(one.path_id) for one in objects], list(own), list(size), shaped, masked, plain])

    def plain(self, image, has_frame):
        if not has_frame and (image.width % 4 or image.height % 4):
            # A page is addressed by its sides, so nothing may be added to them.
            return textures.uncompressed(image)
        return textures.compress(image, has_straight_alpha(image), workers=self.workers)

    def script(self, record, item):
        data = self.original.read(record['object'])
        given = raw = contents(item['file'], item['digest'])
        if record['target'].lower().endswith(('.skel', '.json')):
            raw = spine.for_game(given, script_bytes(data))
            if raw is given and not item.get('whole'):
                # Nothing had to be changed in it, so nobody has read it yet.
                spine.check(given)
            self.whole.append(item['digest'])
        else:
            # Every page needs a texture and a material of the game.
            pages = there = len(spine.read_atlas(raw.decode('utf-8-sig'))['pages'])
            with contextlib.suppress(ValueError):
                there = len(spine.read_atlas(script_bytes(data).decode('utf-8-sig'))['pages'])
            if pages > there:
                raise Reason('missingPage', f'The atlas has {pages} pages, the game has {there}')
        data.m_Script = raw.decode('utf-8', 'surrogateescape')
        data.save()
        self.expected[identity(record['object'])] = hashlib.sha256(raw).digest()
        self.changed.append(record['target'])

    def sound(self, record, item):
        self.expected[identity(record['object'])] = hashlib.sha256(audio.write(self.original.read(record['object']), contents(item['file'], item['digest']), self.streams)).digest()
        self.changed.append(record['target'])

    def values(self, item):
        for obj in object_patch.apply(self.original.env, json.loads(contents(item['file'], item['digest'])), self.original.trees):
            self.expected[identity(obj)] = None
        self.changed.append(item['target'])

    def own_pages(self):
        """The game's own pages, where the user wants those enlarged as well."""
        for record in self.original.records:
            obj, mask = record['object'], record.get('alphaObject')
            if record['kind'] != 'texture' or identity(obj) in self.expected or hd.role_of(self.relative, record['target']) is None:
                continue
            if mask is not None and (identity(mask) in self.expected or identity(mask) in self.winners):
                continue
            data = obj.read()
            size = data.m_Width, data.m_Height
            if hd.target_size(size) is None:
                continue
            role, areas, atlas = self.role(record, self.covers(obj, size, size)[0])
            if role is None:
                continue
            digests = [hashlib.sha256(textures.stored(one.read())).hexdigest() for one in (obj, mask) if one is not None]
            source = {'game': self.relative, 'pathId': str(obj.path_id), **({'maskId': str(mask.path_id)} if mask is not None else {}), **atlas}
            found = self.pages.find(record['target'], role, size, [obj] if mask is None else [obj, mask], (digests[0], digests[1] if mask is not None else None, areas), source)
            if found:
                self.enlarged += len(found)
                for one, blocks in zip([obj] if mask is None else [obj, mask], found):
                    self.put(one, blocks, self.original.labels.get(identity(one), record['target']))
                self.show(obj, found[0], size, size)

    @staticmethod
    def use(item, action, *arguments):
        """A file that cannot be used is its Mod's fault and is reported as that."""
        try:
            action(*arguments)
        except Failure:
            raise
        except DAMAGE as error:
            kind, name = item['kind'], item['name'].partition('/')[2] or item['name']
            code = 'badAtlas' if kind == 'spine' and item['target'].lower().endswith('.atlas') else KINDS[kind]
            other = getattr(error, 'file', None)  # Its mask, for instance.
            raise BadInput(item['mod'], other if other and other != Path(item['file']).name else name, text(error), code_of(error, code)) from error

    def make(self):
        """The bytes of the new bundle, or None when it would be the original."""
        self.winners = {}
        for item in self.task['items']:
            if item.get('record'):
                record = self.original.by_target.get(item['record'])
                if record is None:
                    raise ValueError(f"{self.relative} has no object {item['record']}")
                self.winners[identity(record['object'])] = item
        by_object = {identity(record['object']): record for record in self.original.records}
        # A mask that travels with the winning colour is written with it.
        attached = {pair['file'] for item in self.winners.values() if (pair := item.get('mask'))}
        for oid in [oid for oid, item in self.winners.items() if item['file'] in attached and by_object[oid]['kind'] == 'texture']:
            owners = [record for record in self.original.records if record.get('alphaObject') is not None and identity(record['alphaObject']) == oid]
            if any((winner := self.winners.get(identity(owner['object']))) and winner.get('mask') and winner['mask']['file'] == self.winners[oid]['file'] for owner in owners):
                del self.winners[oid]
        for item in self.task['items']:
            if item['kind'] == 'objects':
                self.use(item, self.values, item)
        for oid, item in self.winners.items():
            record = by_object[oid]
            self.use(item, {'texture': self.picture, 'spine': self.script, 'audio': self.sound}[record['kind']], record, item)
        if self.task.get('originalHD'):
            with reading(self.relative):
                self.own_pages()
        if not self.expected:
            return None
        if self.pages.opened:
            self.pages.opened = {}
            gc.collect()
        before = {identity(obj): (obj.type.name, None if identity(obj) in self.expected else hashlib.sha256(obj.get_raw_data()).digest()) for obj in self.original.env.objects}
        neighbours = self.neighbours()
        self.streams.finish()
        encoded = self.original.bundle.save(packer='lz4')
        # Reading the result back takes as much memory again. The original is not needed for it.
        self.original = self.streams = self.winners = None
        gc.collect()
        self.check(encoded, before, neighbours)
        return encoded

    def neighbours(self):
        """Where the objects that stay have their data in the stream files that others are replaced in."""
        found = []
        for obj in self.original.env.objects if self.streams.files else ():
            if identity(obj) in self.expected or obj.type.name not in ('Texture2D', 'Mesh', 'AudioClip'):
                continue
            data = obj.read()
            if obj.type.name == 'AudioClip':
                place = data.m_Resource and (data.m_Resource.m_Source, data.m_Resource.m_Offset, data.m_Resource.m_Size)
            else:
                place = data.m_StreamData and (data.m_StreamData.path, data.m_StreamData.offset, data.m_StreamData.size)
            if place and (digest := self.streams.digest(*place)):
                found.append((place[0].rsplit('/', 1)[-1], place[1], place[2], digest))
        return found

    def check(self, encoded, before, neighbours):
        """Reads the result back: the same objects, everything else untouched, the new contents whole."""
        env = UnityPy.load(encoded)
        checked = {identity(obj): obj for obj in env.objects}
        if checked.keys() != before.keys() or any(checked[oid].type.name != kind for oid, (kind, _) in before.items()):
            raise ValueError('Generated bundle object identity changed')
        for oid, (_, digest) in before.items():
            if digest is not None and hashlib.sha256(checked[oid].get_raw_data()).digest() != digest:
                raise ValueError('An unrelated PC object changed during serialization')
        for oid, digest in self.expected.items():
            if digest is None:
                continue
            data = checked[oid].read()
            kind = checked[oid].type.name
            stored = textures.stored(data) if kind == 'Texture2D' else clip_data(data) if kind == 'AudioClip' else script_bytes(data)
            if hashlib.sha256(stored).digest() != digest:
                raise ValueError(f'{kind} round-trip check failed')
            if kind == 'Texture2D' and len(data.get_image_data()) < textures.bytes_read(data.m_Width, data.m_Height, data.m_TextureFormat, data.m_MipCount):
                raise ValueError('The game would read past the end of a texture')
        self.kinds = Counter(checked[oid].type.name for oid in self.expected)
        bundle = next(iter(env.files.values()))
        for name, offset, size, digest in neighbours:
            if hashlib.sha256(bundle.files[name].view[offset:offset + size]).digest() != digest:
                raise ValueError('An unrelated PC object lost its data')


def build_one(task):
    """Makes a bundle and returns (its bytes, its index entry), or (None, the pages it lacks)."""
    writer = Writer(task)
    encoded = writer.make()
    if encoded is None:
        return None, {'pages': writer.pages.rows}
    return encoded, {
        'source': task['sourcePath'], 'replacement': 'bundles/' + task['relative'], 'sourceSha256': task['originalHash'],
        'replacementSha256': hashlib.sha256(encoded).hexdigest(), 'outputKey': task['outputKey'], 'textureLayout': 9, 'wholeChains': True,
        'resources': writer.changed, 'logical': task['relative'], 'inputs': sorted({item['name'] for item in task['items']}),
        'assets': task['assets'], 'pages': writer.pages.rows, 'pictures': writer.pictures, '_whole': writer.whole,
        '_stats': {'originalBytes': Path(task['original']).stat().st_size, 'outputBytes': len(encoded), 'objects': dict(writer.kinds), 'enhancedTextures': writer.enlarged}}
