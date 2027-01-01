"""What a Mod holds, read for the manager's preview.

`preview-index` lists the Mod's contents: Spine models put together from their
skeleton, atlas and page textures, pictures with their separate alpha merged,
story portraits with their faces, audio, text, and every object of each bundle.
`preview-extract` writes the listed items the manager asks for, each into a new
directory of its own: skeletons, atlases and textures as they are stored, PNG and
audio files. Nothing is enlarged here. A loose Mod that replaces only some files of a model borrows the rest from
the current game bundle (read only).
"""
import hashlib
import json
import os
import re
import shutil
import struct
from functools import lru_cache
from pathlib import Path, PurePosixPath

import audio
import fsb5
import spine
from model_settings import bundle_trees, model_settings, object_name, resolver, settings_of
from pictures import OTHER_FORMATS, save_png
from preview_files import MAX_LOOSE, Files, Resource, model_resources, sprite_canvas, unhindered, whole_texture
from texture_pairs import ART_MASK
from pc_layout import CHARACTER, _current_file, _listed, bundle_assets, checked_file, current_bundles, game_roots, logical_path, logical_stem, read_bindings, relative_path, requested_bundles

MAX_TEXT = 2 * 1024 * 1024
AUDIO_EXTS = {'.wav': 'audio/wav', '.ogg': 'audio/ogg', '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4'}
TEXT_EXTS = {'.txt', '.json', '.ini'}
ALPHA = re.compile(r'(?:\[alph[ae]\]|_alpha)$', re.I)
PAGE = re.compile(r'__page(\d+)$', re.I)
ATLAS = re.compile(r'__atlas(\d+)$', re.I)
EXPRESSION = re.compile(r'^(\d+)(?:\$\d+)?$')
# Converted skinpacks store the second form as an extra texture of the
# same operator. Only unwrap a complete skin id, never an effect ending in _sp.
EXTRA_ART = re.compile(r'^(char_\d+_[a-z0-9]+)__texture_(\1[_@][a-z0-9]+[#_]\d+_spb?\.png)$', re.I)
EXTRA_BATTLE = re.compile(r'^(char_\d+_[a-z0-9]+)__texture_\1(?:[_@][a-z0-9]+[#_]\d+)?(?:__binding_[a-f0-9]+)?\.png$', re.I)


def item_id(*parts):
    return hashlib.sha256('\0'.join(map(str, parts)).encode('utf-8')).hexdigest()[:16]


def key(name):
    return name.casefold().replace('#', '_').replace('@', '_')


def story_category(bundle, name):
    """The same logical bundle may contain CGs and backgrounds. A converted picture
    carries the texture name after __texture_, even when the file itself was renamed."""
    location = (bundle or '').casefold().removeprefix('game:')
    stem = name.casefold().split('__texture_')[-1]
    if location.startswith('avg/characters/'):
        return 'storyPortrait'
    if location.startswith(('avg/bg/', 'avg/backgrounds/')):
        return 'background'
    if location.startswith(('avg/images/', 'avg/imgs/')):
        return 'background' if stem.startswith(('bg_', 'background_')) else 'cg'
    if stem.startswith(('bg_', 'background_')):
        return 'background'
    if re.match(r'^(?:cg_|avg_\d+_\d+|avg_img_|[a-z]*\d+_i\d+)', stem):
        return 'cg'
    if re.match(r'^avg_(?:npc_|(?:char_)?\d+_[a-z])', stem):
        return 'storyPortrait'
    return None


def card_items(items):
    """AMR's cover order, using item ids so the normal extractor does all decoding.
    A texture used to assemble a figure, a face or a model is never a cover."""
    def rank(item):
        if item['kind'] == 'spine':
            return {'dynamic': 0, 'front': 4, 'battle': 4, 'build': 5, 'other': 6, 'back': 7}.get(item['role'])
        if item['kind'] == 'portrait':
            return 2
        if item['kind'] != 'image':
            return None
        stem = PurePosixPath(item['name']).stem.casefold().split('__texture_')[-1]
        if ALPHA.search(stem) or PAGE.search(stem) or stem == 'alpha' or EXPRESSION.fullmatch(stem):
            return None
        if item.get('type') == 'Texture2D':
            return 9
        return {'illustration': 1, 'storyPortrait': 2, 'cg': 2, 'background': 3, 'other': 8}.get(item.get('category'))
    ranked = [(weight, item['id']) for item in items if (weight := rank(item)) is not None]
    ranked.sort(key=lambda pair: pair[0])
    primary = [value for weight, value in ranked if weight < 8]
    if primary or any(item['kind'] == 'spine' for item in items):
        return primary
    return [value for _, value in ranked]


def category(name):
    """The kind of model or picture a resource name stands for, as the manager labels it."""
    name = key(name)
    if '__texture_' in name:
        return 'effect'
    if re.match(r'^(?:sp_|entry_)?dyn_(?:illust|portrait|entrance)_', name):
        return 'dynamic'
    if re.match(r'^(?:front|back|build)_(?:char|token|trap)_', name) or re.match(r'^char_\d+_[a-z0-9]+(?:_[a-z0-9]+_?\d*)?$', name):
        return 'chibi'
    if 'enemy_' in name:
        return 'enemy'
    if name.startswith(('token_', 'trap_')):
        return 'summon'
    if re.match(r'^(?:(?:sp_)?illust_)?char_', name):
        return 'illustration'
    if name.startswith('avg_'):
        return 'storyPortrait'
    return 'other'


def role(name):
    """What a Spine model is in the game: the battle chibi facing front or back, the base chibi,
    the dynamic illustration, its entrance or its small portrait; other models (enemies, summons)."""
    name = key(name)
    if name.startswith('dyn_entrance_') or (name.startswith(('dyn_', 'sp_dyn_', 'entry_dyn_')) and re.search(r'_start(?=_\d+$|$)', name)):
        return 'entrance'
    if name.startswith('dyn_portrait_'):
        return 'portrait'
    if name.startswith(('dyn_', 'sp_dyn_', 'entry_dyn_')):
        return 'dynamic'
    for prefix in ('build', 'front', 'back'):
        if name.startswith(prefix + '_'):
            return prefix
    # Some operators have just one battle skeleton, attached to "Spine"
    # instead of separate Front and Back objects.
    if re.match(r'^char_\d+_[a-z0-9]+(?:_|$)', name):
        return 'battle'
    return 'other'


def subject(name):
    """The outfit a resource belongs to, as the game's skin keys name it (char_002_amiya,
    char_003_kalts_boc#6): its name without the kind of picture or model and without an
    entrance mark. # and @ stay as the game writes them."""
    stem = re.sub(r'\.(?:png|skel|json|atlas)$', '', name, flags=re.I)
    stem = re.sub(r'^(?:front_|back_|build_|(?:sp_|entry_)?dyn_(?:illust|portrait|entrance)_|(?:sp_)?illust_)', '', stem, flags=re.I)
    return re.sub(r'_spb?$', '', re.sub(r'_start(?=[#@]|$)', '', stem, flags=re.I), flags=re.I)


def material_textures(obj, cache):
    if obj.path_id not in cache:
        cache[obj.path_id] = dict(obj.read_typetree().get('m_SavedProperties', {}).get('m_TexEnvs', []))
    return cache[obj.path_id]


def bundle_models(trees, resolve, materials=None):
    """Resolve the actual material references. A battle page and a full
    illustration frequently have the same texture name in a skinpack."""
    if materials is None:
        materials = {}
    owners = {}
    for tree in trees.values():
        reference = tree.get('skeletonDataAsset')
        if isinstance(reference, dict):
            owners.setdefault(reference.get('m_PathID'), tree.get('m_GameObject'))
    for oid, tree in trees.items():
        skeleton = resolve(tree.get('skeletonJSON'), 'TextAsset')
        if skeleton is None:
            continue
        atlases = []
        for atlas_ref in tree.get('atlasAssets', []):
            atlas_tree = trees.get(atlas_ref.get('m_PathID')) if atlas_ref.get('m_FileID') == 0 else None
            atlas = resolve((atlas_tree or {}).get('atlasFile'), 'TextAsset')
            if atlas is None:
                continue
            pages = []
            for material_ref in atlas_tree.get('materials', []):
                material = resolve(material_ref, 'Material')
                textures = material_textures(material, materials) if material else {}
                main = resolve(textures.get('_MainTex', {}).get('m_Texture'), 'Texture2D')
                if main is None:
                    continue
                alpha = resolve(textures.get('_AlphaTex', {}).get('m_Texture'), 'Texture2D')
                pages.append((main, alpha))
            atlases.append((atlas, pages))
        name = re.sub(r'\.(?:skel|json)(?:\.txt)?$', '', object_name(skeleton), flags=re.I)
        owner = resolve(owners.get(oid), 'GameObject')
        direction = object_name(owner) if owner is not None else ''
        if direction.lower() not in ('front', 'back'):
            direction = ''
        label = (direction.lower() + '_' if direction else '') + name
        yield oid, label, skeleton, atlases


def portrait_groups(tree, resolve):
    """Current sprites use 1$1, 2$1 … in spriteGroups. Earlier portraits
    use 1, 2 …, a separate alphaTex per sprite and a single FacePos."""
    groups = tree.get('spriteGroups') or []
    if not groups and 'FacePos' in tree and 'FaceSize' in tree:
        groups = [tree]
    result = []
    for group in groups:
        entries = []
        for entry in group.get('sprites') or []:
            sprite = resolve(entry.get('sprite'), 'Sprite')
            if not sprite:
                continue
            alpha = resolve(entry.get('alphaTex'), 'Texture2D')
            entries.append((sprite, alpha, bool(entry.get('isWholeBody'))))
        if not entries:
            continue
        size = group.get('faceSize') or group.get('FaceSize') or {}
        overlay = size.get('x', 0) > 0 and size.get('y', 0) > 0
        # One sprite group is one variant. Where no face rectangle exists
        # the other sprites replace the entire figure, even in old bundles
        # which omit isWholeBody or leave it false on every expression.
        body = next((part for part in entries if not part[2] and not EXPRESSION.fullmatch(object_name(part[0]))), entries[0])
        faces, numbers = [], set()
        for index, part in enumerate(entries, 1):
            if part is body:
                continue
            sprite, alpha, whole = part
            name = object_name(sprite)
            match = EXPRESSION.fullmatch(name) or re.search(r'_(\d+)$', name)
            number = int(match[1]) if match else index
            while not number or number in numbers:
                number += 1
            numbers.add(number)
            faces.append((number, sprite, alpha, whole or not overlay))
        result.append((group, body[0], body[1], sorted(faces, key=lambda face: face[0])))
    return result


def game_character_bundles(roots, ids):
    """The current game bundles of operators: their art, chibis and dynamic illustrations, their
    voices in every language and their story portraits."""
    found = {relative.casefold(): (relative, file) for relative, file in current_bundles(roots, ids)}
    prefixes = tuple(value.casefold() for value in ids) + tuple('avg_' + value.casefold()[5:] + '_' for value in ids)
    for root in roots:
        for directory in ['avg/characters'] + ['audio/sound_beta_2/' + entry.name for entry in (os.scandir(root / 'audio/sound_beta_2') if (root / 'audio/sound_beta_2').is_dir() else []) if entry.name.startswith('voice')]:
            folder = checked_file(root, directory)
            if not folder.is_dir():
                continue
            for file in folder.glob('*.ab'):
                if not file.name.casefold().startswith(prefixes):
                    continue
                stem = logical_stem(file).casefold()
                if not any(stem == prefix or stem.startswith(prefix if prefix.endswith('_') else prefix + '_') for prefix in prefixes):
                    continue
                relative = file.relative_to(root).as_posix()
                # Voice packs are optional downloads the hot update list does not name as they lie.
                if directory.startswith('audio/') or _listed(root, relative, roots):
                    found.setdefault(logical_path(relative).casefold(), (logical_path(relative), file))
    return [found[name] for name in sorted(found)]


def sound_length(file):
    """The length of a sound file in seconds, or None. Only MP3 has to be read in full."""
    try:
        size = file.stat().st_size
        with file.open('rb') as stream:
            head = stream.read(65536)
            kind = audio.sniff(head)
            if kind == '.wav' and size > len(head):
                (_, _, _, _, block, _), start, _ = audio._wav(head)
                stored, = struct.unpack_from('<I', head, start - 4)
                clip = audio.describe(head)
                return round(min(stored, size - start) / block / clip.frequency, 3)
            if kind == '.ogg' and size > 2 * len(head):
                stream.seek(-len(head), os.SEEK_END)
                head += stream.read()
            elif size > MAX_LOOSE:
                return None
            elif kind != '.fsb':
                head += stream.read()
        return round(audio.describe(head).seconds, 3)
    except (ValueError, struct.error, IndexError, ZeroDivisionError, OSError):
        return None


def bundle_picture_pairs(objects, resolve, excluded, material_cache=None):
    """Explicit material links may use a smaller mask. A name alone is only
    evidence for a unique, same-size pair with neither texture spoken for."""
    if material_cache is None:
        material_cache = {}
    materials, sprite_textures = {}, {}
    reserved = set(excluded)
    for oid, obj in objects.items():
        if obj.type.name == 'Material':
            textures = material_textures(obj, material_cache)
            alpha = resolve(textures.get('_AlphaTex', {}).get('m_Texture'), 'Texture2D')
            if alpha is not None:
                reserved.add(alpha.path_id)
                main = resolve(textures.get('_MainTex', {}).get('m_Texture'), 'Texture2D')
                if main is not None:
                    materials.setdefault(main.path_id, set()).add(alpha.path_id)
        elif obj.type.name == 'Sprite':
            render = obj.read_typetree().get('m_RD', {})
            main = resolve(render.get('texture'), 'Texture2D')
            alpha = resolve(render.get('alphaTexture'), 'Texture2D')
            if main is not None:
                sprite_textures[oid] = main.path_id
                # Portraits and Sprites with their own masks are rendered
                # through their own decoders, including the Sprite's crop.
                if oid in excluded or alpha is not None:
                    reserved.add(main.path_id)
            if alpha is not None:
                reserved.add(alpha.path_id)

    sprites = set(sprite_textures.values())
    textures, art = {}, set()
    for oid, obj in objects.items():
        if obj.type.name != 'Texture2D' or (oid in reserved and oid not in sprites):
            continue
        data = obj.read()
        name = key(data.m_Name)
        if oid in sprites:
            art.add(name)
        if oid not in reserved:
            textures[oid] = (name, data.m_Width, data.m_Height)
    pairs, colours, masks = {}, {}, {}
    for oid, (name, width, height) in textures.items():
        if oid in materials:
            ids = materials[oid]
            if len(ids) == 1:
                pairs[oid] = objects[next(iter(ids))]
            continue
        bare = ALPHA.sub('', name)
        bucket = masks if bare != name else colours
        bucket.setdefault((bare, width, height), []).append(oid)
    for identity, ids in colours.items():
        possible = masks.get(identity, ())
        if len(ids) == len(possible) == 1:
            pairs[ids[0]] = objects[possible[0]]
    # If Spine metadata is missing its atlas may still be listed. Only the
    # Sprite's own texture can represent the named art in the picture tabs.
    return {oid: mask for oid, mask in pairs.items() if oid in sprites or textures[oid][0] not in art}, sprite_textures


def pair_alpha(resources):
    """Pictures by name, each with its separate alpha texture."""
    pictures = {}
    alphas = {}
    for resource in resources:
        stem = PurePosixPath(resource.name).stem
        bare = ALPHA.sub('', stem)
        (alphas if bare != stem else pictures)[key(bare)] = resource
    for name, resource in pictures.items():
        if resource.alpha is None and name in alphas:
            resource.alpha = alphas.pop(name)
    # Converted art uses illust_<outfit> for the Sprite and
    # <operator>__texture_<outfit>[alpha] for its separate transparency.
    # Keep the stage, skin and low-resolution "b" suffix. A same-named
    # material page has already claimed its mask above.
    for name, mask in list(alphas.items()):
        match = ART_MASK.fullmatch(name)
        if not match or name in pictures:
            continue
        art = pictures.get('illust_' + match[2])
        if not art or art.alpha is not None or art.bundle != mask.bundle:
            continue
        if not art.bundle and PurePosixPath(art.source).parent != PurePosixPath(mask.source).parent:
            continue
        art.alpha = alphas.pop(name)
        art.fallback_alpha = True
    return pictures, alphas


@lru_cache(maxsize=1)
def theme_art(file, stamp):
    """The game's theme chooser and art magazine store same-named sprites in different folders."""
    from worker import MAX_BUNDLE, UnityPy
    if stamp[0] > MAX_BUNDLE:
        raise ValueError('Theme gallery exceeds size limit')
    result = {}
    for asset in UnityPy.load(file.read_bytes()).assets:
        for bundle in asset.objects.values():
            if bundle.type.name != 'AssetBundle':
                continue
            for name, entry in bundle.read_typetree()['m_Container']:
                match = re.search(r'/hometheme/(previewitem|artmagazinediyitem)/(tm_\w+)\.png$', name.casefold())
                if not match:
                    continue
                obj = asset.objects.get(entry['asset']['m_PathID'])
                if obj and obj.type.name == 'Sprite':
                    kind = 'themePreview' if match[1] == 'previewitem' else 'themeIcon'
                    result[match[2], kind] = obj
    return result


class Contents:
    def __init__(self, request):
        self.files = Files(request.get('blocks') is True)
        self.roots = game_roots(request.get('gamePath'))
        self.items = []
        self.companions = []
        self.makers = {}
        self.warnings = []
        self.atlas_files = set()
        self.titles = None
        self.bundles = []
        self.linked_effects = request.get('linkedEffects') is True
        characters = request.get('gameCharacters')
        if characters is not None:
            # An operator's own resources in the game, read only.
            if not isinstance(characters, list) or not characters or len(characters) > 8 or any(not isinstance(value, str) or not CHARACTER.fullmatch(value) for value in characters) or not self.roots:
                raise ValueError('Invalid game character selection')
            self.root = None
            # An operator with forms (Amiya) brings the resources of each form.
            import gamedata
            forms = gamedata.operator_forms(self.roots)
            characters = list(dict.fromkeys(value for character in characters for value in [character, *(form for form, _ in forms.get(character, []))]))
            self.read_bundles(game_character_bundles(self.roots, characters))
            self.finish()
            return
        from convert import is_bundle
        self.root = Path(request['source']).resolve(strict=True)
        if self.root.is_file():
            if not is_bundle(self.root):
                raise ValueError('Not an asset bundle')
            theme = request.get('themeId')
            if theme and re.fullmatch(r'tm_\w+', theme):
                try:
                    self.add_theme_art(theme)
                except Exception as error:
                    self.warnings.append({'code': 'themeArt', 'detail': str(error)[:240]})
            self.read_bundles([(self.root.name, self.root)])
            self.finish()
            return
        from worker import safe_name, source_files
        inputs = source_files(self.root)
        known = set(inputs)
        bindings = read_bindings(self.root, known=known)
        # The manager keeps the bindings of converted copies in its own store and passes them on.
        supplied = request.get('bindings') or []
        if not isinstance(supplied, list) or len(supplied) > 20000:
            raise ValueError('Invalid resource bindings')
        for item in supplied:
            file = self.root / relative_path(item['file'])
            if file in known:
                bindings.setdefault(file, {'bundle': relative_path(item['bundle']), 'target': safe_name(item['target'])})
        loose = []
        bundles = []
        for file in inputs:
            relative = file.relative_to(self.root).as_posix()
            if is_bundle(file):
                bundles.append((relative, file))
                continue
            binding = bindings.get(file, {})
            loose.append(Resource(binding.get('target', file.name), relative, file=file, bundle=binding.get('bundle')))
        # Converted story packs can contain a hundred unrelated bundles, each with
        # its own "1$1" face. Group by binding, never by the hashed directory name.
        story, remaining = {}, []
        for resource in loose:
            if resource.bundle and resource.bundle.lower().startswith('avg/characters/') and resource.name.lower().endswith('.png'):
                story.setdefault(logical_path(resource.bundle), []).append(resource)
            else:
                remaining.append(resource)
        for bundle, textures in sorted(story.items()):
            self.add_story(bundle, textures)
        self.add_loose(remaining)
        self.read_bundles(bundles)
        self.finish()

    def add_theme_art(self, theme):
        for root in self.roots:
            file = _current_file(root, 'arts/ui/hometheme/common.ab', self.roots)
            if not file:
                continue
            stat = file.stat()
            art = theme_art(file, (stat.st_size, stat.st_mtime_ns))
            for variant in (theme, theme + '_all', theme + '_form_2'):
                for kind in ('themePreview', 'themeIcon'):
                    obj = art.get((variant, kind))
                    if obj:
                        self.add({'id': item_id(kind, variant), 'kind': 'image', 'category': kind,
                                  'name': variant, 'source': self.root.name, 'origin': 'game'},
                                 lambda out, obj=obj: self.write_object_picture(out, obj))
            break

    def read_bundles(self, bundles):
        if len(bundles) > 100:
            raise ValueError('Too many bundles in one Mod')
        self.bundles = bundles
        for relative, file in bundles:
            try:
                self.add_bundle(relative, file)
            except Exception as error:
                self.warnings.append({'code': 'bundleUnreadable', 'file': relative, 'detail': str(error)[:240]})

    def finish(self):
        """Low-resolution copies (illust_..#12b, .._2b) of a picture the list already shows are left out.
        Items of an operator with forms say which form (a profession) they belong to, and the
        operator's own illustrations their elite stage (_1 default, _1+ elite 1, _2 elite 2)."""
        for item in self.items:
            location = item.get('bundle') or item['source']
            if item['kind'] == 'image':
                kind = story_category(location, item['name'])
                if kind:
                    item['category'] = kind
                    if '__texture_' in item['name']:
                        item['name'] = item['name'].split('__texture_')[-1]
                        item['subject'] = subject(item['name'])
        # Only a listing with multiple operator ids can have a row for professions.
        # A first look at a single Mod need not unpack the game's data tables.
        def operator(item):
            named = item.get('subject') or PurePosixPath(item.get('bundle') or item['source']).name
            owner = CHARACTER.search(named)
            if owner:
                return owner.group(0).lower()
            story = re.search(r'avg_(\d+_[a-z][a-z0-9]*)_\d', named + '_0', re.I)
            return 'char_' + story.group(1).lower() if story else None
        owners = [operator(item) for item in self.items]
        if self.roots and len(set(owners) - {None}) > 1:
            import gamedata
            try:
                professions = {form: profession for forms in gamedata.operator_forms(self.roots).values() for form, profession in forms}
            except Exception as error:
                self.warnings.append({'code': 'operatorForms', 'detail': str(error)[:240]})
                professions = {}
            for item, owner in zip(self.items, owners):
                if owner in professions:
                    item['form'] = professions[owner]
        for item in self.items:
            # Story portrait bundles name their pictures char_002_amiya_1 too; they are not elite art.
            if item.get('category') in ('storyPortrait', 'cg', 'background'):
                continue
            stage = re.fullmatch(r'(char_\d+_[a-z0-9]+)_(1\+?|2)', item.get('subject') or '', re.I) if item['kind'] == 'image' else None
            if stage:
                item['stage'] = stage.group(2)
            # The special version of an outfit's art (sp_dyn_illust_…, …_sp).
            if re.search(r'^sp_|_spb?(?:\.png)?$', item['name'], re.I):
                item['special'] = True
        # Keep the auxiliary sprite available to the comparison window.
        # It has its own binding even when the normal list shows only the plate.
        stems = {}
        for item in self.items:
            if item.get('category') == 'illustration' and item.get('type') != 'Texture2D':
                stems[key(re.sub(r'\.png$', '', item['name'], flags=re.I))] = item['id']
        for item in self.items:
            stem = key(re.sub(r'\.png$', '', item['name'], flags=re.I))
            if (item.get('category') == 'illustration' and item.get('type') != 'Texture2D'
                    and stem.endswith('b') and stem[:-1] in stems):
                self.companions.append({**item, 'companionOf': stems[stem[:-1]]})
        dropped = {item['id'] for item in self.companions}
        self.items = [item for item in self.items if item['id'] not in dropped]

    def voice_title(self, bundle, clip):
        if self.titles is None:
            import gamedata
            try:
                self.titles = gamedata.voice_titles(self.roots) if self.roots else {}
            except Exception as error:
                self.warnings.append({'code': 'voiceTitles', 'detail': str(error)[:240]})
                self.titles = {}
        return self.titles.get((PurePosixPath(logical_path(bundle)).stem + '/' + clip).casefold())

    def add(self, item, maker):
        if item['id'] in self.makers:
            return
        self.items.append(item)
        self.makers[item['id']] = maker

    def add_story(self, bundle, textures):
        colours = [res for res in textures if not ALPHA.search(PurePosixPath(res.name).stem)]
        # A single picture already has everything needed. Without the game
        # there is no face placement data, so keep the individual pictures.
        if not self.roots or (len(colours) == 1 and not EXPRESSION.fullmatch(PurePosixPath(colours[0].name).stem.split('__texture_')[-1])):
            self.add_loose(textures)
            return
        name = PurePosixPath(bundle).stem
        self.add({'id': item_id('loose-portrait', bundle), 'kind': 'portrait', 'name': name,
                  'source': textures[0].source, 'bundle': bundle, 'category': 'storyPortrait',
                  'subject': name, 'origin': 'mod'},
                 lambda out: self.write_bound_portrait(out, bundle, textures))

    def write_bound_portrait(self, out, bundle, textures):
        # Read the selected bundle only. Match the same Texture2Ds as a build
        # (including disambiguated names), without building or saving a bundle.
        from worker import bundle_records, normalized
        by_name = {normalized(resource.name): resource for resource in textures}
        for _, file in requested_bundles(self.roots, [bundle]):
            records, _, _, env = bundle_records(file, return_env=True)
            replacements = {id(record['object']): by_name[normalized(record['target'])]
                            for record in records if normalized(record['target']) in by_name}
            for asset in env.assets:
                asset.place = str(file), logical_path(bundle)
                resolve = resolver(asset.objects)
                groups = [group for tree in bundle_trees(asset.objects).values()
                          for group in portrait_groups(tree, resolve)]
                if not groups:
                    continue
                # Sprite data point at the colour texture. Some older components
                # supply the mask directly, outside the Sprite's render data.
                used = set()
                def draw(sprite, alpha, out, name):
                    render = sprite.read_typetree()['m_RD']
                    main = resolve(render.get('texture'), 'Texture2D')
                    alpha = alpha or resolve(render.get('alphaTexture'), 'Texture2D')
                    colour = replacements.get(id(main))
                    mask = replacements.get(id(alpha))
                    if colour or mask:
                        used.add(sprite.path_id)
                    if colour is None and alpha is None:
                        return self.write_sprite(out, name, sprite)
                    if alpha and not mask:
                        mask = Resource('', bundle, obj=alpha)
                    return self.files.texture(out, name, Resource('', bundle, file=colour.file if colour else None, obj=main, alpha=mask))
                result = self.write_portrait(out, groups, draw)
                if used:
                    return result
        # A game update can remove a bundle. Keep the Mod's complete figures
        # available instead of substituting an unrelated figure from the game.
        pictures, _ = pair_alpha(textures)
        bodies = [res for key, res in sorted(pictures.items())
                  if not EXPRESSION.fullmatch(key.split('__texture_')[-1]) and key.split('__texture_')[-1] != 'alpha']
        if not bodies:
            raise ValueError('Missing story portrait body')
        return self.write_portrait(out, [({}, res, None, []) for res in bodies], lambda res, _, out, name: self.files.texture(out, name, res))

    def bind_model_pages(self, textures, local_models):
        """Recover page-only replacements through the game's material references.
        A local skeleton or atlas takes precedence over borrowing a whole model."""
        from worker import bundle_records, normalized
        candidates = {}
        for resource in textures:
            bundle = resource.bundle
            if not bundle or not bundle.lower().startswith(('chararts/', 'skinpack/', 'charpack/', 'arts/dynchars/')):
                continue
            stem = ALPHA.sub('', PurePosixPath(resource.name).stem)
            model = key(ATLAS.sub('', PAGE.sub('', stem)))
            if model in local_models:
                continue
            if (role(model) in ('front', 'back', 'build', 'dynamic', 'portrait', 'entrance')
                    or re.fullmatch(r'char_\d+_[a-z0-9]+', model) or EXTRA_BATTLE.fullmatch(stem + '.png')):
                candidates.setdefault(bundle, {})[normalized(resource.name)] = resource
        if not candidates:
            return textures
        consumed = set()
        for bundle, resources in candidates.items():
            try:
                for relative, file in requested_bundles(self.roots, [bundle]):
                    records, _, _, env = bundle_records(file, return_env=True)
                    replacements = {id(r['object']): resources[normalized(r['target'])]
                                    for r in records if normalized(r['target']) in resources}
                    if not replacements:
                        continue
                    pair_alpha(resources.values())
                    for asset in env.assets:
                        asset.place = str(file), logical_path(relative)
                        for oid, label, skeleton, atlases in bundle_models(bundle_trees(asset.objects), resolver(asset.objects)):
                            if not atlases or any(not pages for _, pages in atlases):
                                continue
                            matched = [replacements[id(obj)] for _, pages in atlases for pair in pages
                                       for obj in pair if id(obj) in replacements]
                            if not matched:
                                continue
                            # Some single-facing prefabs name the skeleton after the
                            # outfit. The page exported by the worker carries the role.
                            first = ATLAS.sub('', PAGE.sub('', ALPHA.sub('', PurePosixPath(matched[0].name).stem)))
                            if role(first) in ('front', 'back', 'build'):
                                label = first
                            if key(label) in local_models:
                                continue
                            parts = model_resources(relative, skeleton, atlases, replacements)
                            self.add_model(label, parts, bundle, f'bound:{relative}:{oid}', borrowed_source=matched[0].source)
                            consumed.update(matched)
                            consumed.update(res.alpha for res in matched if res.alpha is not None)
            except Exception as error:
                # Keep the loose pictures reachable if the original bundle is unavailable.
                self.warnings.append({'code': 'bundleUnreadable', 'file': bundle, 'detail': str(error)[:240]})
        self.atlas_files.update(res.source for res in consumed)
        return [res for res in textures if res not in consumed]

    # Loose files: models by the names the tools give them, the rest by type.
    def add_loose(self, resources):
        skeletons, atlases, textures, others = {}, {}, [], []
        for resource in resources:
            suffix = PurePosixPath(resource.name).suffix.lower()
            stem = PurePosixPath(resource.name).stem
            if suffix == '.skel' or (suffix == '.json' and role(stem) != 'other'):
                skeletons[key(stem)] = resource
            elif suffix == '.atlas':
                atlases[key(stem)] = resource
            elif suffix == '.png' or suffix in OTHER_FORMATS:
                # An import makes them PNG files of that name.
                resource.name = PurePosixPath(resource.name).stem + '.png'
                textures.append(resource)
            else:
                others.append(resource)
        models = set(skeletons) | {ATLAS.sub('', atlas) for atlas in atlases}
        if self.roots:
            textures = self.bind_model_pages(textures, models)
        pictures, alphas = pair_alpha(textures)
        used = set()
        for name in sorted(models):
            model_atlases = sorted((atlas for atlas in atlases if atlas == name or ATLAS.sub('', atlas) == name), key=lambda atlas: int(ATLAS.search(atlas).group(1)) if ATLAS.search(atlas) else 0)
            pages = {atlas: sorted((page for page in pictures if page == atlas or PAGE.sub('', page) == atlas), key=lambda page: int(PAGE.search(page).group(1)) if PAGE.search(page) else 0) for atlas in model_atlases}
            label = skeletons[name].name if name in skeletons else atlases[model_atlases[0]].name
            parts = {'skeleton': skeletons.get(name), 'atlases': [(atlases[atlas], [pictures[page] for page in pages[atlas]]) for atlas in model_atlases]}
            if not model_atlases and self.roots:
                # Keep custom pages alongside a custom skeleton even when only
                # the atlas needs to be borrowed from the game.
                pages[name] = [page for page in pictures if ATLAS.sub('', PAGE.sub('', page)) == name]
                parts['pages'] = {page: pictures[page] for page in pages[name]}
            used.update(page for names in pages.values() for page in names)
            for names in pages.values():
                for page in names:
                    self.atlas_files.update(resource.source for resource in (pictures[page], pictures[page].alpha) if resource is not None)
            bundle = next((resource.bundle for resource in [parts['skeleton'], *(atlas for atlas, _ in parts['atlases'])] if resource is not None and resource.bundle), None)
            self.add_model(PurePosixPath(label).stem, parts, bundle, 'loose:' + name)
        for name, resource in sorted(pictures.items()):
            if name in used:
                continue
            art = EXTRA_ART.fullmatch(resource.name)
            if art:
                # Keep the original file and binding intact. The preview uses
                # the same name as the Sprite in the game's own skinpack.
                resource.name = art[2]
            elif '__texture_' in name and not story_category(resource.bundle, resource.name):
                self.atlas_files.add(resource.source)
            self.add_picture(resource)
        # Separate masks are inputs, not additional illustrations or covers.
        self.atlas_files.update(resource.source for resource in alphas.values())
        for resource in others:
            stem, suffix = PurePosixPath(resource.name).stem, PurePosixPath(resource.name).suffix.lower()
            if suffix in AUDIO_EXTS or suffix == '.fsb':
                entry = {'id': item_id('audio', resource.source), 'kind': 'audio', 'name': stem, 'source': resource.source, 'origin': 'mod'}
                if resource.bundle:
                    entry['bundle'] = resource.bundle
                    title = self.voice_title(resource.bundle, stem)
                    if title:
                        entry['title'] = title
                length = sound_length(resource.file)
                if length is not None:
                    entry['length'] = length
                self.add(entry, lambda out, resource=resource: self.write_sound(out, resource.data(), resource.name))
            elif suffix in TEXT_EXTS:
                self.add({'id': item_id('text', resource.source), 'kind': 'text', 'name': resource.name, 'source': resource.source, 'origin': 'mod'}, lambda out, resource=resource: self.write_text(out, resource.data()))

    def add_picture(self, resource, kind='image'):
        self.add({'id': item_id(kind, resource.source, resource.name), 'kind': kind, 'name': resource.name, 'category': category(resource.name), 'subject': subject(resource.name), 'source': resource.source, 'origin': resource.origin, 'alpha': resource.alpha is not None, **({'bundle': resource.bundle} if resource.bundle else {})},
                 lambda out: self.write_picture(out, resource))

    def add_model(self, label, parts, bundle, identity, settings=None, borrowed_source=None):
        """A Spine model; parts the Mod leaves out come from the game bundle it replaces, so
        without the game such a model is not listed."""
        missing = parts['skeleton'] is None or not parts['atlases'] or any(not pages for _, pages in parts['atlases'])
        if missing and not self.roots:
            return
        item = {'id': item_id('spine', identity), 'kind': 'spine', 'name': label, 'category': category(label), 'role': role(label), 'subject': subject(label), 'source': (parts['skeleton'] or parts['atlases'][0][0]).source, 'origin': 'mod' if self.root else 'game'}
        if bundle:
            item['bundle'] = bundle
        if borrowed_source:
            item['source'] = borrowed_source
        if missing or borrowed_source:
            item['borrowed'] = True
        def make(out):
            complete = self.complete(label, parts, bundle) if missing else parts
            known = settings
            # A loose model moves and is framed as the one of the game bundle it replaces.
            if known is None and bundle and self.roots:
                known = {key(name): facts for name, facts in settings_of(self.roots, bundle).items()}.get(key(label))
            return self.files.model(out, complete['skeleton'], complete['atlases'], item['role'], known)
        self.add(item, make)

    def complete(self, label, parts, bundle):
        records = self.game_resources(label, bundle)
        found = {key(resource.name): resource for resource in records}
        pictures, _ = pair_alpha(records)
        name = key(label)
        skeleton = parts['skeleton'] or found.get(name + '.skel') or found.get(name + '.json')
        atlases = parts['atlases']
        if not atlases:
            atlas_names = sorted((value for value in found if value.endswith('.atlas') and (value[:-6] == name or ATLAS.sub('', value[:-6]) == name)))
            atlases = [(found[value], []) for value in atlas_names]
        pictures.update(parts.get('pages', {}))
        completed = []
        for atlas, pages in atlases:
            stem = key(PurePosixPath(atlas.name).stem)
            if not pages:
                pages = [pictures[page] for page in sorted(page for page in pictures if page == stem or PAGE.sub('', page) == stem)]
            completed.append((atlas, pages))
        if skeleton is None or not completed or any(not pages for _, pages in completed):
            raise ValueError('The Mod and the current game do not hold this whole model')
        return {'skeleton': skeleton, 'atlases': completed}

    def game_resources(self, label, bundle):
        if not self.roots:
            raise ValueError('The game path is needed for the parts this Mod leaves out')
        from worker import bundle_records
        if bundle:
            sources = requested_bundles(self.roots, [bundle])
        else:
            ids = {match.lower() for match in CHARACTER.findall(label)}
            sources = current_bundles(self.roots, ids, [label + '.skel']) if ids else []
        resources = []
        for relative, file in sources:
            records, _, _, env = bundle_records(file, return_env=True)
            for asset in env.assets:
                asset.place = str(file), logical_path(relative)
            resources.extend(Resource(record['target'], 'game:' + logical_path(relative), origin='game', obj=record['object']) for record in records)
        return resources

    # Bundles: models through their Spine components, portraits, then every object.
    def add_bundle(self, relative, file):
        from worker import MAX_BUNDLE, UnityPy, clip_data
        if file.stat().st_size > MAX_BUNDLE:
            raise ValueError('Bundle exceeds 512 MiB')
        from convert import identity
        env = UnityPy.load(file.read_bytes())
        logical = identity(env)[0] or logical_path(relative)
        for asset in env.assets:
            asset.place = str(file), logical
            objects = asset.objects
            trees = bundle_trees(objects)
            if self.linked_effects and self.roots and not any(obj.type.name in ('Texture2D', 'Sprite', 'TextAsset') for obj in objects.values()):
                effects = {pair['toEffect'].casefold() for tree in trees.values()
                           for pair in (tree.get('_replaceEffectPairs') or []) if isinstance(pair, dict) and pair.get('toEffect')}
                if effects:
                    self.add_effects(relative, effects)
            resolve = resolver(objects)
            settings = model_settings(objects, trees, resolve)

            used = set()
            materials = {}
            for oid, label, skeleton, atlases in bundle_models(trees, resolve, materials):
                if not atlases or any(not pages for _, pages in atlases):
                    self.warnings.append({'code': 'incompleteModel', 'file': relative, 'asset': object_name(skeleton)})
                    continue
                used.add(skeleton.path_id)
                for atlas, pages in atlases:
                    used.add(atlas.path_id)
                    used.update(obj.path_id for pair in pages for obj in pair if obj is not None)
                self.add_model(label, model_resources(relative, skeleton, atlases), None, f'bundle:{relative}:{oid}', settings.get(skeleton.path_id, {}))
            portrait_masks = set()
            for oid, tree in trees.items():
                groups = portrait_groups(tree, resolve)
                if not groups:
                    continue
                for _, body, mask, faces in groups:
                    used.add(body.path_id)
                    used.update(sprite.path_id for _, sprite, _, _ in faces)
                    if mask is not None:
                        portrait_masks.add(mask.path_id)
                    portrait_masks.update(alpha.path_id for _, _, alpha, _ in faces if alpha is not None)
                name = object_name(groups[0][1])
                self.add({'id': item_id('portrait', relative, oid), 'kind': 'portrait', 'name': re.sub(r'\$\d+$', '', name), 'category': 'storyPortrait', 'source': relative, 'origin': 'mod' if self.root else 'game', 'variants': len(groups)},
                         lambda out, groups=groups: self.write_portrait(out, groups))
            alphas, sprite_textures = bundle_picture_pairs(objects, resolve, used | portrait_masks, materials)
            for main_id, alpha in alphas.items():
                main = objects[main_id]
                resource = Resource(object_name(main) + '.png', relative, obj=main, alpha=Resource('', relative, obj=alpha))
                self.add({'id': item_id('picture', relative, main_id), 'kind': 'image', 'name': resource.name, 'category': category(resource.name), 'subject': subject(resource.name), 'source': relative, 'origin': 'mod' if self.root else 'game', 'alpha': True},
                         lambda out, resource=resource: self.write_picture(out, resource))
            for oid, obj in sorted(objects.items(), key=lambda entry: (entry[1].type.name, entry[0])):
                kind = obj.type.name
                # The pages a skeleton uses are part of it, not pictures of their own.
                if kind not in ('Texture2D', 'Sprite', 'TextAsset', 'AudioClip') or (kind in ('Texture2D', 'Sprite') and oid in used):
                    continue
                # A sprite of a picture listed with its alpha merged is that picture again.
                if kind == 'Sprite' and sprite_textures.get(oid) in alphas:
                    continue
                clip = obj.read() if kind == 'AudioClip' else None
                name = clip.m_Name if clip is not None else object_name(obj)
                entry = {'id': item_id('object', relative, oid), 'kind': {'Texture2D': 'image', 'Sprite': 'image', 'TextAsset': 'text', 'AudioClip': 'audio'}[kind], 'name': name, 'type': kind, 'source': relative, 'origin': 'mod' if self.root else 'game', 'bundleObject': True}
                if kind == 'AudioClip':
                    entry['bundle'] = logical
                    # The clip's own record of its length lists it without decoding it. In a Mod it
                    # is often still that of the clip it replaces.
                    entry['length'] = round(float(clip.m_Length or 0), 3)
                    if self.root:
                        try:
                            data = clip_data(clip)
                            if data[:4] != b'FSB5':
                                entry['length'] = round(audio.describe(data).seconds, 3)
                        except (ValueError, struct.error, IndexError):
                            pass
                    title = self.voice_title(relative, name)
                    if title:
                        entry['title'] = title
                if kind in ('Texture2D', 'Sprite'):
                    entry['category'] = category(name + '.png')
                    entry['subject'] = subject(name)
                    self.add(entry, lambda out, obj=obj: self.write_object_picture(out, obj))
                elif kind == 'TextAsset':
                    self.add(entry, lambda out, obj=obj: self.write_text(out, Resource('', relative, obj=obj).data()))
                else:
                    self.add(entry, lambda out, obj=obj: self.write_clip(out, obj))

    def add_effects(self, relative, effects):
        """Some summon skins only redirect a particle effect. Restrict preview
        to the named prefab's own preload slice in the shared game bundle."""
        from worker import MAX_BUNDLE, UnityPy
        paths = {'dyn/battle/prefabs/effects/' + name + '.prefab' for name in effects}
        for _, (bundle, assets) in (bundle_assets(self.roots) or {}).items():
            if not any(name.casefold() in paths for name in assets):
                continue
            file = next((f for r in self.roots if (f := _current_file(r, bundle, self.roots))), None)
            if not file or file.stat().st_size > MAX_BUNDLE:
                continue
            for asset in UnityPy.load(file.read_bytes()).assets:
                asset.place = str(file), bundle
                resolve = resolver(asset.objects)
                for obj in asset.objects.values():
                    if obj.type.name != 'AssetBundle':
                        continue
                    ab = obj.read()
                    for path, info in ab.m_Container:
                        if path.casefold() not in paths:
                            continue
                        local = [asset.objects.get(p.m_PathID) for p in ab.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize]
                                 if p.m_FileID == 0]
                        primary = set()
                        for entry in local:
                            if entry and entry.type.name == 'Material':
                                props = entry.read_typetree().get('m_SavedProperties', {})
                                main = dict(props.get('m_TexEnvs', [])).get('_MainTex', {})
                                image = resolve(main.get('m_Texture'), 'Texture2D')
                                if image:
                                    primary.add(image.path_id)
                        for texture in local:
                            if not texture or texture.type.name != 'Texture2D':
                                continue
                            if primary and texture.path_id not in primary:
                                continue
                            name = object_name(texture)
                            if ALPHA.search(name):
                                continue
                            self.add({'id': item_id('effect', bundle, texture.path_id), 'kind': 'image', 'category': 'effect',
                                      'name': name, 'source': relative, 'effectBundle': bundle, 'origin': 'game'},
                                     lambda out, texture=texture: self.write_object_picture(out, texture))

    def write_picture(self, out, resource):
        return self.files.texture(out, 'image', resource)

    def write_sprite(self, out, name, sprite, alpha=None):
        """A sprite. The usual one shows a whole texture, which is written as that."""
        whole = whole_texture(sprite)
        if whole:
            texture, mask, shown = whole
            mask = alpha or mask
            return self.files.texture(out, name, Resource('', '', obj=texture, alpha=Resource('', '', obj=mask) if mask is not None else None), shown)
        picture = sprite_canvas(sprite, alpha)
        save_png(picture, out / (name + '.png'))
        return {'image': name + '.png', 'mask': None, 'width': picture.width, 'height': picture.height}

    def write_object_picture(self, out, obj):
        return self.write_sprite(out, 'image', obj) if obj.type.name == 'Sprite' else self.write_picture(out, Resource('', '', obj=obj))

    def write_portrait(self, out, groups, draw=None):
        """A story portrait: per variant the figure, and its expressions in their numbered order. The
        figure is the sprite not named by a number (avg_4014_lunacu_1$1); an expression marked
        isWholeBody replaces the whole figure, the others go where the figure shows its face."""
        variants = []
        draw = draw or (lambda sprite, alpha, out, name: self.write_sprite(out, name, sprite, alpha))
        for variant, (group, body, alpha, numbered) in enumerate(groups, 1):
            figure = draw(body, alpha, out, f'v{variant}-body')
            width, height = figure['width'], figure['height']
            expressions = [{**draw(sprite, mask, out, f'v{variant}-{number}'), 'number': number, 'whole': whole} for number, sprite, mask, whole in numbered]
            position = group.get('facePos') or group.get('FacePos') or {}
            size = group.get('faceSize') or group.get('FaceSize') or {}
            # The game measures the place in its own figure. A Mod's may have another resolution.
            rect = body.read_typetree().get('m_Rect') or {} if group else {}
            across, down = width / (rect.get('width') or width), height / (rect.get('height') or height)
            variants.append({**figure, 'expressions': expressions,
                             'face': {'x': position.get('x', 0) * across, 'y': position.get('y', 0) * down,
                                      'width': size.get('x', 0) * across, 'height': size.get('y', 0) * down}})
        return {'variants': variants, 'faceVersion': 1}

    def write_audio(self, out, data, suffix):
        name = 'audio' + suffix
        (out / name).write_bytes(data)
        return {'audio': name, 'type': AUDIO_EXTS[suffix]}

    def write_sound(self, out, data, name=''):
        """What a sound is says its content: Mods give FSB5 banks, WAV and Ogg the same names. Its
        true length goes with it, a Mod's clip often still has the original's."""
        suffix = '.m4a' if data[4:8] == b'ftyp' else audio.sniff(data)
        if suffix is None:
            named = PurePosixPath(name).suffix.lower()
            return self.write_audio(out, data, named) if named in AUDIO_EXTS else {'unsupported': 'unknown'}
        try:
            seconds = {'length': round(audio.describe(data).seconds, 3)} if suffix != '.m4a' else {}
        except (ValueError, struct.error, IndexError):
            seconds = {}
        if suffix == '.fsb':
            suffix, decoded = fsb5.decode(data)
            if not suffix:
                return {'unsupported': 'fsb5', 'reason': decoded, 'codec': fsb5.read_bank(data).codec, **seconds}
            data = decoded
        return {**self.write_audio(out, data, suffix), **seconds}

    def write_clip(self, out, obj):
        from worker import clip_data
        clip = obj.read()
        data = clip_data(clip)
        result = self.write_sound(out, data)
        if 'unsupported' in result:
            result.update(channels=clip.m_Channels, frequency=clip.m_Frequency)
        return {'length': clip.m_Length, **result}

    def write_text(self, out, data):
        if spine.is_binary_skeleton(data):
            return {'binary': True, 'size': len(data), 'spine': True}
        text = data[:MAX_TEXT].decode('utf-8', 'replace')
        if text.count('\ufffd') > max(16, len(text) // 50) or '\x00' in text:
            return {'binary': True, 'size': len(data)}
        (out / 'text.txt').write_text(text, encoding='utf-8')
        return {'text': 'text.txt', 'size': len(data), 'truncated': len(data) > MAX_TEXT}


def looks_alike(first, second):
    """Whether two pictures show the same thing, whatever their size or encoding."""
    from PIL import Image, ImageChops, ImageStat
    pictures = []
    for file in (first, second):
        with Image.open(file) as image:
            pictures.append(image.convert('RGBA').resize((32, 32), Image.Resampling.BOX))
    return max(ImageStat.Stat(ImageChops.difference(*pictures)).mean) < 8


def preview_is_atlas(root, atlas_files):
    """Whether the picture at the Mod's root (preview.png) is one of its atlas pages or effect textures,
    resized or re-encoded: imports used to take one as the card picture."""
    previews = [entry.path for entry in os.scandir(root) if entry.is_file(follow_symlinks=False) and re.fullmatch(r'preview\.(?:png|jpe?g|webp)', entry.name, re.I)]
    for preview in previews[:1]:
        for relative in atlas_files:
            try:
                if looks_alike(preview, root / relative):
                    return True
            except Exception:
                continue
    return False


def index(request, contents=None):
    contents = contents or Contents(request)
    result = {'success': True, 'items': contents.items, 'cardItems': card_items(contents.items), 'bundles': [relative for relative, _ in contents.bundles], 'atlasFiles': sorted(contents.atlas_files), 'warnings': contents.warnings}
    if contents.companions:
        result['companions'] = contents.companions
    if request.get('checkPreview') and contents.root is not None and contents.root.is_dir() and contents.atlas_files:
        result['previewIsAtlas'] = preview_is_atlas(contents.root, sorted(contents.atlas_files))
    return result


def extract(request, contents=None):
    """Writes each requested item into output/<id>; a finished one is never rewritten."""
    output = Path(request['output']).resolve()
    if request.get('source'):
        root = Path(request['source']).resolve(strict=True)
        if output.is_relative_to(root) or root.is_relative_to(output):
            raise ValueError('Output must be outside the Mod')
    if request.get('gamePath') and output.is_relative_to(Path(request['gamePath']).resolve().parent):
        raise ValueError('Game directory is read-only')
    ids = request.get('items')
    if not isinstance(ids, list) or not ids or len(ids) > 64 or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{16}', value) for value in ids):
        raise ValueError('Invalid preview selection')
    contents = contents or Contents(request)
    output.mkdir(parents=True, exist_ok=True)
    results = {}
    for value in ids:
        maker = contents.makers.get(value)
        if maker is None:
            results[value] = {'error': 'missing'}
            continue
        target = output / value
        if (target / 'result.json').is_file():
            results[value] = json.loads((target / 'result.json').read_text(encoding='utf-8'))
            continue
        partial = output / (value + '.partial')
        if partial.exists():
            shutil.rmtree(partial)
        partial.mkdir()
        try:
            result = maker(partial)
        except FileNotFoundError as error:
            # A toggle may rename the source while an item is being read.
            # Don't turn a transient miss into a permanent result.json.
            shutil.rmtree(partial)
            if request.get('source') and not root.exists():
                raise
            results[value] = {'error': str(error)[:500]}
            continue
        except Exception as error:
            result = {'error': str(error)[:500]}
        (partial / 'result.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
        if target.exists():
            shutil.rmtree(target)
        unhindered(lambda: os.replace(partial, target))
        results[value] = result
    return {'success': True, 'results': results, 'warnings': contents.warnings}
