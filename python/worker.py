"""Read PC/mobile Unity bundles and export selected resources outside the game.

Bindings come from AssetBundle preloads and Spine object references, not object
order: front/back textures frequently have exactly the same m_Name.
"""
import contextlib
import hashlib
import json
import lzma
import os
import platform
import re
import sys
import traceback
from pathlib import Path

import errors
from lz4ak import decompress_lz4ak
from texture_pairs import normalized
from pc_layout import CHARACTER, RESOURCE_MANIFEST, game_roots, logical_stem

MAX_BUNDLE = 512 * 1024 * 1024
BUNDLE_EXTS = {".ab", ".bundle", ".unity3d"}


def decompress_unity_lzma(data, size):
    """UnityFS stores the output size separately. Legacy writers may also emit an end marker."""
    if len(data) < 5 or not 0 <= size <= MAX_BUNDLE:
        raise ValueError("Invalid UnityFS LZMA block bounds")
    rest, lc = divmod(data[0], 9)
    pb, lp = divmod(rest, 5)
    # No match can reach beyond the start of the block. Limit both the
    # decoder's dictionary and its output before loading any node data.
    window = max(4096, min(size, int.from_bytes(data[1:5], "little")))
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[
        dict(id=lzma.FILTER_LZMA1, dict_size=window, lc=lc, lp=lp, pb=pb),
    ])
    result = decoder.decompress(memoryview(data)[5:], max_length=size + 1)
    if len(result) != size:
        raise ValueError("UnityFS LZMA block size mismatch")
    return result


def _load_unity():
    global UnityPy, CompressionFlags, Texture2DConverter, CompressionHelper
    if sys.platform == 'win32' and platform._uname_cache is None:
        # astc_encoder asks archspec for the processor, which asks for the name of the system. On
        # Windows that is a WMI query of 0.2 to 0.4 seconds, whose answer nobody uses.
        version = sys.getwindowsversion()
        platform._uname_cache = platform.uname_result('Windows', '', str(version.major), f'{version.major}.{version.minor}.{version.build}', 'AMD64')
    import UnityPy
    from UnityPy.enums import CompressionFlags
    from UnityPy.export import Texture2DConverter
    from UnityPy.helpers import CompressionHelper
    CompressionHelper.DECOMPRESSION_MAP[CompressionFlags.LZHAM] = decompress_lz4ak
    CompressionHelper.DECOMPRESSION_MAP[CompressionFlags.LZMA] = decompress_unity_lzma


# The program itself only passes requests on. Modules that read bundles import this one by name.
if __name__ != "__main__":
    _load_unity()


def safe_name(name):
    if not name or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith((".", " ")) or name in (".", ".."):
        raise ValueError("Unsafe resource name")
    if re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", name, re.I):
        raise ValueError("Reserved resource name")
    return name


def source_files(root, *, max_files=20000, manifests=None):
    """The resource files below root. Each directory is listed once and nothing is asked about
    a single file: a deployment of thirty thousand files is looked through by every build and
    every patch, and a question per file took longer than building the patch."""
    files = []
    def visit(directory):
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name.lower()
                if manifests is not None and entry.name == RESOURCE_MANIFEST:
                    if entry.is_symlink() or entry.is_junction() or not entry.is_file(follow_symlinks=False):
                        raise ValueError("Invalid resource manifest")
                    manifests.append(Path(entry.path))
                    continue
                if name.startswith(".") or name.startswith(("disable_", "disabled_")) or name in ("logs", "dump"):
                    continue
                # Nothing below a link is reached, so no file found here lies outside root.
                if entry.is_symlink() or entry.is_junction():
                    raise ValueError("Linked source is not supported")
                if entry.is_dir(follow_symlinks=False):
                    visit(entry.path)
                elif entry.is_file(follow_symlinks=False) and not re.match(r"^(preview[._]|_cover|(?:readme|licen[cs]e|copying)(?:[.]|$)|tags[.]json$|info[.]json$)", entry.name, re.I):
                    files.append(Path(entry.path))
                if len(files) > max_files:
                    raise ValueError("Too many files")
    visit(root)
    return sorted(files)


def _views(env, file, aliases):
    """Each serialized file of a bundle as itself, then as each bundle a Mod was
    made for whose assets moved into it: only the objects those assets load,
    named after that bundle."""
    for asset in env.assets:
        yield asset, logical_stem(file), asset.objects
        for stem, paths in aliases:
            allowed = set()
            for obj in asset.objects.values():
                if obj.type.name != 'AssetBundle':
                    continue
                data = obj.read()
                allowed.add(obj.path_id)
                for container, info in data.m_Container:
                    if container.casefold() in paths:
                        allowed.add(info.asset.m_PathID)
                        allowed.update(pointer.m_PathID for pointer in data.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize] if pointer.m_FileID == 0)
            if len(allowed) > 1:
                yield asset, stem, {oid: obj for oid, obj in asset.objects.items() if oid in allowed}


def object_name(obj):
    """UnityPy can read the name without unpacking Sprite meshes or binary TextAsset scripts."""
    peek = getattr(obj, 'peek_name', None)
    name = peek() if peek is not None else None
    return name if name is not None else obj.read().m_Name


def clip_data(clip):
    """The bytes an AudioClip plays, as they lie in its bundle: usually an FSB5 bank, in Mods
    often a plain WAV or Ogg file."""
    if clip.m_AudioData:
        return bytes(clip.m_AudioData)
    resource = clip.m_Resource
    if not resource or not resource.m_Size:
        raise ValueError('Audio clip without data')
    from UnityPy.helpers.ResourceReader import get_resource_data
    return bytes(get_resource_data(resource.m_Source, clip.object_reader.assets_file, resource.m_Offset, resource.m_Size))


def by_id(name, obj, suffix):
    """A target for an object whose name does not tell it from others: only its path id does."""
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).rstrip('. ') or 'unnamed'
    return f'{label}__id_{obj.path_id & 0xFFFFFFFFFFFFFFFF:016x}{suffix}'


def bundle_records(file, return_env=False, aliases=(), data=None):
    """What a Mod can replace in a bundle: a record per Texture2D, per skeleton and atlas of a Spine
    model, and per AudioClip, with the name Mod files use for it (`target`), its path id and type.
    A path id is the same in the Android and the PC bundle. Objects that share a name get a target
    made of their path id; only a binding with that id reaches them.
    aliases: (stem, casefolded asset paths) of bundles that moved into this one.
    data: the bundle itself, when `file` only names it."""
    if (len(data) if data is not None else file.stat().st_size) > MAX_BUNDLE:
        raise ValueError("Bundle exceeds 512 MiB")
    # Loading bytes keeps UnityPy dependency resolution within the supplied AB.
    env = UnityPy.load(file.read_bytes() if data is None else data)
    records = []
    platforms = sorted({int(asset.target_platform) for asset in env.assets})
    skipped = []
    for asset, naming, objects in _views(env, file, aliases):
        first_record = len(records)
        trees = {}
        contexts = {}
        material_refs = {}
        alpha_refs = {}
        alpha_transforms = {}
        for oid, obj in objects.items():
            if obj.type.name == "MonoBehaviour":
                try:
                    trees[oid] = obj.read_typetree()
                except Exception:
                    pass
            elif obj.type.name == 'AssetBundle':
                container_data = obj.read()
                for container, info in container_data.m_Container:
                    if not container.endswith('.prefab'):
                        continue
                    for pointer in container_data.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize]:
                        if pointer.m_FileID == 0:
                            contexts.setdefault(pointer.m_PathID, set()).add(Path(container).stem)
            elif obj.type.name == 'Sprite':
                rd = obj.read_typetree().get('m_RD', {})
                main, mask = rd.get('texture', {}), rd.get('alphaTexture', {})
                if main.get('m_FileID') == 0 and main.get('m_PathID') and mask.get('m_PathID'):
                    main_id = main['m_PathID']
                    alpha_refs.setdefault(main_id, set()).add(mask['m_PathID'] if mask.get('m_FileID') == 0 else None)
                    alpha_transforms.setdefault(main_id, True)
            elif obj.type.name == 'Material':
                material = obj.read_typetree()
                properties = dict(material.get('m_SavedProperties', {}).get('m_TexEnvs', []))
                main_property = properties.get('_MainTex', {})
                alpha_property = properties.get('_AlphaTex', {})
                main_pointer = main_property.get('m_Texture', {})
                alpha_pointer = alpha_property.get('m_Texture', {})
                if main_pointer.get('m_FileID') == 0 and main_pointer.get('m_PathID'):
                    main_id = main_pointer['m_PathID']
                    alpha_id = alpha_pointer.get('m_PathID', 0) if alpha_pointer.get('m_FileID', 0) == 0 else None
                    alpha_refs.setdefault(main_id, set()).add(alpha_id)
                    same_transform = all(main_property.get(key) == alpha_property.get(key) for key in ('m_Scale', 'm_Offset'))
                    alpha_transforms[main_id] = alpha_transforms.get(main_id, True) and (not alpha_id or same_transform)
                for prop, texture in material.get('m_SavedProperties', {}).get('m_TexEnvs', []):
                    pointer = texture.get('m_Texture', {})
                    if pointer.get('m_FileID') == 0:
                        material_refs.setdefault(pointer.get('m_PathID'), set()).add(str(material.get('m_Name', '')) + '/' + prop)
        # Such a chibi used to be converted as its pages alone, under a texture's name. The pages
        # keep that name beside the model's, so the Mods converted then stay bound.
        earlier_pages = set()
        skeleton_names = {}
        for tree in trees.values():
            pointer = tree.get('skeletonJSON', {})
            skeleton = objects.get(pointer.get('m_PathID')) if pointer.get('m_FileID') == 0 else None
            if skeleton and skeleton.type.name == 'TextAsset':
                skeleton_names.setdefault(object_name(skeleton).casefold(), set()).add(skeleton.path_id)

        def resolve(pointer):
            if not isinstance(pointer, dict) or pointer.get("m_FileID") != 0:
                return None
            return objects.get(pointer.get("m_PathID"))

        def add(obj, target, kind):
            target = safe_name(target)
            record = {"target": target, "kind": kind, "object": obj, "source": file.name, "asset": object_name(obj), "pathId": obj.path_id, "type": obj.type.name}
            if kind == 'texture':
                refs = alpha_refs.get(obj.path_id, set())
                record['alphaAmbiguous'] = len(refs) > 1 or None in refs
                alpha_id = next(iter(refs)) if len(refs) == 1 else None
                alpha = objects.get(alpha_id)
                if alpha and alpha.type.name == 'Texture2D':
                    record['alphaObject'] = alpha
                    record['alphaTransformCompatible'] = alpha_transforms.get(obj.path_id, False)
            records.append(record)

        # Static portraits use the prefab's dependency span to distinguish the
        # illustration texture from the same-named battle and base textures.
        for obj in objects.values():
            if obj.type.name != "AssetBundle":
                continue
            data = obj.read()
            for container, info in data.m_Container:
                stem = Path(container).stem
                prefix = ""
                if stem.startswith("illust_"):
                    prefix = stem
                elif "/charavatars/" in container or "/charportraits/" in container:
                    prefix = re.sub(r"^(dyn/|arts/)+", "", container).rsplit(".", 1)[0].replace("/", "_")
                if not prefix:
                    continue
                for ref in data.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize]:
                    texture = objects.get(ref.m_PathID) if ref.m_FileID == 0 else None
                    if not texture or texture.type.name != "Texture2D":
                        continue
                    name = object_name(texture)
                    bare = prefix.removeprefix("illust_")
                    alpha = re.search(r"(\[alpha\]|\[alphe\]|_alpha)$", name, re.I)
                    base_name = name[:alpha.start()] if alpha else name
                    if base_name.casefold() not in (stem.casefold(), bare.casefold()) and not prefix.startswith(("charavatars_", "charportraits_")):
                        continue
                    add(texture, prefix + ("[alpha]" if alpha else "") + ".png", "texture")

        # Follow SkeletonAnimation -> SkeletonData -> atlas -> material -> texture.
        for tree in trees.values():
            skeleton = resolve(tree.get("skeletonJSON"))
            if not skeleton or skeleton.type.name != "TextAsset":
                continue
            skeleton_id = next((oid for oid, value in trees.items() if value is tree), None)
            single = False
            own_name = object_name(skeleton)
            base = re.sub(r"\.(skel|json)(?:\.txt)?$", "", own_name, flags=re.I)
            directions = set()
            for component in trees.values():
                if component.get("skeletonDataAsset", {}).get("m_PathID") == skeleton_id:
                    go = resolve(component.get("m_GameObject"))
                    if go and go.type.name == "GameObject":
                        direction = object_name(go).lower()
                        if direction in ("front", "back"):
                            directions.add(direction)
            if len(directions) == 1:
                key = next(iter(directions)) + "_" + base
            elif not directions and base.lower().startswith(("build_", "dyn_illust_", "sp_dyn_illust_", "entry_dyn_illust_", "dyn_portrait_", "dyn_entrance_", "token_", "trap_")):
                key = base
                if len(skeleton_names.get(own_name.casefold(), set())) > 1:
                    owners = contexts.get(skeleton.path_id, set())
                    if len(owners) == 1:
                        key = next(iter(owners))
            elif not directions and CHARACTER.match(base) and len(contexts.get(skeleton.path_id, ())) == 1:
                # A chibi on a plain "Spine" object. Its prefab says what it is: an outfit's base
                # chibi (build_..., where the skeleton itself is named without the prefix), or a
                # battle chibi with one skeleton for both sides, which stands where the front one does.
                owner = next(iter(contexts[skeleton.path_id]))
                if owner.lower().startswith("build_") and CHARACTER.match(owner[6:]):
                    key = owner
                elif owner.lower() == "defaultskin":
                    key = "front_" + base
                elif CHARACTER.match(owner):
                    key = "front_" + owner
                else:
                    skipped.append({"code": "ambiguousSpine", "file": file.name, "asset": base})
                    continue
                single = True
            else:
                skipped.append({"code": "ambiguousSpine", "file": file.name, "asset": base})
                continue
            group = [(skeleton, key + (".json" if own_name.endswith(".json") else ".skel"), "spine")]
            atlas_refs = tree.get("atlasAssets", [])
            complete = bool(atlas_refs)
            for atlas_index, atlas_ref in enumerate(atlas_refs):
                atlas_tree = trees.get(atlas_ref.get("m_PathID"), {}) if atlas_ref.get('m_FileID') == 0 else {}
                atlas = resolve(atlas_tree.get("atlasFile"))
                materials = atlas_tree.get("materials", [])
                if not atlas or not materials:
                    complete = False
                    break
                atlas_key = key + (f"__atlas{atlas_index + 1}" if len(atlas_refs) > 1 else "")
                group.append((atlas, atlas_key + ".atlas", "spine"))
                for page_index, material_ref in enumerate(materials):
                    material = resolve(material_ref)
                    if not material:
                        complete = False
                        break
                    props = material.read_typetree().get("m_SavedProperties", {}).get("m_TexEnvs", [])
                    textures = dict(props)
                    page_key = atlas_key + (f"__page{page_index + 1}" if len(materials) > 1 else "")
                    for prop, suffix in (("_MainTex", ""), ("_AlphaTex", "[alpha]")):
                        texture = resolve(textures.get(prop, {}).get("m_Texture"))
                        if texture and texture.type.name == "Texture2D":
                            group.append((texture, page_key + suffix + ".png", "texture"))
            if not complete:
                skipped.append({"code": "missingDependency", "file": file.name, "asset": base})
                continue
            if not any(item[2] == "texture" for item in group):
                skipped.append({"code": "missingDependency", "file": file.name, "asset": base})
                continue
            for item in group:
                add(*item)
                if single and item[2] == "texture":
                    earlier_pages.add(id(item[0]))
        # Dynamic packages also contain independent effect textures. Keep them
        # explicitly scoped to their bundle, rather than matching global names.
        used = {id(record['object']) for record in records[first_record:]} - earlier_pages
        textures_by_name = {}
        for obj in objects.values():
            if obj.type.name == 'Texture2D' and id(obj) not in used:
                textures_by_name.setdefault(object_name(obj).casefold(), []).append(obj)
        for same_name in textures_by_name.values():
            signatures = {}
            for obj in same_name:
                references = sorted(normalized(value) for value in material_refs.get(obj.path_id, set()) | contexts.get(obj.path_id, set()))
                signature = hashlib.sha256('\n'.join(references).encode()).hexdigest()[:12] if references else ''
                signatures.setdefault(signature, []).append(obj)
            for signature, objects_with_signature in signatures.items():
                if len(objects_with_signature) != 1:
                    skipped.append({'code': 'ambiguousAsset', 'file': file.name, 'asset': object_name(objects_with_signature[0])})
                    for obj in objects_with_signature:
                        add(obj, by_id(naming + '__texture_' + object_name(obj), obj, '.png'), 'texture')
                    continue
                obj = objects_with_signature[0]
                # Reference names distinguish same-named effect textures without
                # depending on object order or version-specific numeric IDs.
                label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', object_name(obj)).rstrip('. ')
                suffix = '__binding_' + signature if len(same_name) > 1 else ''
                add(obj, naming + '__texture_' + (label or 'unnamed') + suffix + '.png', 'texture')
                # A supplementary sheet can be named simply "atlas#0". Only
                # assign it to artwork when a single prefab owns the texture.
                owners = contexts.get(obj.path_id, ())
                if len(owners) == 1:
                    owner = re.fullmatch(r'(?:sp_)?illust_(char_\d+_[a-z0-9]+_(?:1\+?|2|[a-z0-9]+[#@]\d+))b?', next(iter(owners)), re.I)
                    if owner:
                        records[-1]['appearanceAliases'] = [owner[1].lower()]
                if id(obj) in earlier_pages:
                    records[-1]['earlierName'] = True
        # A model without a recognised place in the game still has its skeleton and atlas.
        recorded = {id(record['object']) for record in records[first_record:]}
        for tree in trees.values():
            for field in ('skeletonJSON', 'atlasFile'):
                script = resolve(tree.get(field))
                if script and script.type.name == 'TextAsset' and id(script) not in recorded:
                    recorded.add(id(script))
                    name = object_name(script)
                    suffix = '.atlas' if field == 'atlasFile' else '.json' if name.endswith('.json') else '.skel'
                    add(script, by_id(re.sub(r'\.(?:skel|json|atlas)(?:\.txt)?$', '', name, flags=re.I), script, suffix), 'spine')
        for obj in objects.values():
            if obj.type.name == 'AudioClip':
                add(obj, re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', object_name(obj)).rstrip('. ') + '.wav', 'audio')
    unique = {}
    shared = {}
    for record in records:
        key = normalized(record["target"])
        if key in unique and unique[key]["object"] is not record["object"]:
            shared.setdefault(key, [unique[key]]).append(record)
        else:
            unique[key] = record
    for key, same in shared.items():
        skipped.append({"code": "ambiguousAsset", "file": file.name, "asset": unique.pop(key)["target"]})
        for record in same:
            stem, suffix = os.path.splitext(record['target'])
            target = by_id(stem, record['object'], suffix)
            if '__id_' not in stem and not record.get('earlierName'):
                unique.setdefault(normalized(target), dict(record, target=target))
    result = (list(unique.values()), skipped, platforms)
    return (*result, env) if return_env else result


def astc_file_header(raw, width, height):
    """The length of an .astc file header in front of a texture's blocks, or 0.
    Mod tools that replace a texture often store the whole .astc file. The game
    skips its 16-byte header; read as a block, it puts every block one place
    late, which moves the picture one block to the right. A static illustration
    hides that, a Spine atlas does not."""
    if len(raw) < 16 or bytes(raw[:4]) != b'\x13\xab\xa1\x5c':
        return 0
    block_x, block_y, block_z = raw[4], raw[5], raw[6]
    def size(position):
        return int.from_bytes(raw[position:position + 3], 'little')
    # Only a header that describes this very texture, followed by all of its blocks.
    if not block_x or not block_y or block_z != 1 or (size(7), size(10), size(13)) != (width, height, 1):
        return 0
    blocks = -(-width // block_x) * -(-height // block_y)
    return 16 if len(raw) - 16 >= blocks * 16 else 0


def texture_picture(data):
    """A texture's picture, read past a file header stored with its blocks."""
    raw = data.get_image_data()
    if not raw:
        return data.image
    header = astc_file_header(raw, data.m_Width, data.m_Height)
    # The image property calls get_image_data again, rereading streamed
    # textures from the resource file while the first copy is still live.
    reader = data.object_reader
    return Texture2DConverter.parse_image_data(raw[header:] if header else raw, data.m_Width, data.m_Height, data.m_TextureFormat, getattr(reader, 'version', (0, 0, 0, 0)), getattr(reader, 'platform', 0), getattr(data, 'm_PlatformBlob', None))


def texture_image(record, merge_alpha=False):
    image = texture_picture(record['object'].read())
    if image.mode != 'RGBA':
        image = image.convert('RGBA')
    if merge_alpha:
        if record.get('alphaAmbiguous') or not record.get('alphaTransformCompatible', True):
            raise ValueError('Separate alpha uses ambiguous references or different UV transforms')
        alpha_data = record['alphaObject'].read()
        mask = texture_picture(alpha_data)
        alpha = mask.getchannel('R') if mask.mode in ('RGB', 'RGBA') else mask.convert('RGB').getchannel('R')
        del mask
        if alpha.size != image.size:
            from PIL import Image
            mode = getattr(getattr(alpha_data, 'm_TextureSettings', None), 'm_FilterMode', None)
            if mode not in (0, 1, 2):
                raise ValueError('Separate alpha dimensions differ and its sampler mode is unknown')
            record['alphaResampling'] = {'from': list(alpha.size), 'to': list(image.size), 'filter': 'nearest' if mode == 0 else 'bilinear'}
            alpha = alpha.resize(image.size, Image.Resampling.NEAREST if mode == 0 else Image.Resampling.BILINEAR)
        # Unity's split-alpha representation stores alpha in the red channel.
        # Follow the material reference, using the same merge as SpriteHelper.
        image.putalpha(alpha)
    return image


def failure(error):
    """What a caller is told of an error."""
    return errors.answer(error)


def progress(phase, done, total):
    """One line per step on stderr: the caller only stops work that falls silent."""
    try:
        sys.stderr.write(f'QAQR-PROGRESS\t{phase}\t{done}\t{total}\n')
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass


def action_of(name):
    """The function of a request. Each imports what it needs: a comparison of files on disk need
    not wait for the bundle reader."""
    if name is None:
        import convert
        return convert.analyse
    if name == 'convert':
        import convert
        return convert.convert
    if name == 'export':
        import export
        return export.export
    if name == 'check-skeletons':
        import skeleton_check
        return skeleton_check.run
    if name == 'model-settings':
        import model_settings
        return model_settings.run
    if name == 'texture-rows':
        import texture_rows
        return texture_rows.run
    if name == 'operator-parts':
        from pc_layout import operator_parts
        return lambda request: {'success': True, 'operators': operator_parts(request['gamePath'])}
    if name == 'review-import':
        import import_review
        return import_review.run
    if name == 'group-previews':
        import preview_groups
        return preview_groups.group
    if name == 'compare-parts':
        import compare_parts
        return compare_parts.run
    if name == 'story-image-titles':
        return story_titles
    if name == 'build-bundles':
        from bundle_builder import build_bundles
        return build_bundles
    if name == 'prepare':
        from bundle_builder import prepare
        return prepare
    if name == 'enhance':
        import enhance
        return enhance.run
    if name in ('preview-index', 'preview-extract'):
        import preview
        return preview.index if name == 'preview-index' else preview.extract
    if name == 'self-check':
        return self_check
    raise ValueError(f'Unknown action: {name}')


def story_titles(request):
    from gamedata import resource_names
    from story_index import story_index
    roots = game_roots(request.get('gamePath'))
    return {'success': True, **story_index(roots), 'names': resource_names(roots)}


def self_check(request):
    """Which compiled parts this build has. The build script asks after making it."""
    import native
    from UnityPy.helpers.TypeTreeHelper import read_typetree_boost
    return {'success': True, 'typetree': read_typetree_boost is not None,
            'kernels': all(hasattr(native.library(), name) for name in ('normalize_lz4ak', 'encode_png', 'ogg_page_crc', 'count_page_alpha', 'bc7_encode'))}


def run(request):
    return action_of(request.get('action'))(request)


def answered(error):
    """The answer to a request that failed. The whole trace goes to stderr."""
    try:
        traceback.print_exception(error, file=sys.stderr)
    except (AttributeError, OSError, ValueError):
        pass
    return failure(error)


def serve():
    from serve import Resident
    if __name__ != "__main__":
        Resident(run).lines(sys.stdin.buffer, sys.stdout.buffer, answered)
        return
    # The first request can arrive while UnityPy is still being imported.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        Resident(run, pool.submit(_load_unity)).lines(sys.stdin.buffer, sys.stdout.buffer, answered)


def once():
    # Scoped operations may carry several complete binding documents.
    limit = 32 * 1024 * 1024
    try:
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Worker request exceeds 32 MiB")
        with contextlib.redirect_stdout(sys.stderr):
            result = run(json.loads(raw.decode("utf-8")))
    except Exception as error:
        result = answered(error)
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    # A large build makes bundles in processes of its own: they start as this program does.
    import multiprocessing
    multiprocessing.freeze_support()
    serve() if "--serve" in sys.argv else once()
