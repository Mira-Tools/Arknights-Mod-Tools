"""How a preview writes pictures and models: textures as the bytes the game stores, or as PNG, and
skeletons and atlases as the files they are. The manager reads all of them itself.

`.bct` is the container of the texture store: b'BCT1', the length of a JSON header, the header, the
blocks of its pictures as one LZ4 block, first row last."""
import json
import shutil
import struct
import time

import lz4.block

from model_settings import object_name
from pictures import MAX_PIXELS, read_picture, save_png
from texture_pairs import scaled, use_mask

BC7, RGBA32 = 25, 4
MAX_LOOSE = 256 * 1024 * 1024


def unhindered(action):
    """A short-lived Windows reader can block a rename. Retry that alone, keeping what was decoded."""
    for attempt in range(8):
        try:
            return action()
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


class Resource:
    """A file of the Mod, or an object of a bundle, under the name the game knows it by."""

    def __init__(self, name, source, origin='mod', file=None, obj=None, alpha=None, bundle=None):
        self.name, self.source, self.origin, self.file, self.obj, self.alpha, self.bundle = name, source, origin, file, obj, alpha, bundle
        self.fallback_alpha = False

    def data(self):
        if self.file is not None:
            if self.file.stat().st_size > MAX_LOOSE:
                raise ValueError('File is too large')
            return self.file.read_bytes()
        script = self.obj.read().m_Script
        return script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)

    def picture(self):
        if self.file is not None:
            picture = read_picture(self.file)
        else:
            from worker import texture_picture
            data = self.obj.read()
            if data.m_Width * data.m_Height > MAX_PIXELS:
                raise ValueError('Texture is too large')
            picture = texture_picture(data)
            if picture.mode != 'RGBA':
                picture = picture.convert('RGBA')
        if self.alpha is not None and use_mask(picture, self.fallback_alpha):
            # Unity's split alpha keeps the alpha in the red channel of a second texture.
            alpha = self.alpha.picture().getchannel('R')
            picture.putalpha(scaled(alpha, picture.size))
        return picture

    def facts(self):
        """Where the picture comes from, in the form the texture rows take, and how the game stores it."""
        mask = self.alpha
        if self.file is not None:
            place = {'file': str(self.file), 'mask': str(mask.file) if mask is not None and mask.file is not None else None}
            # Such a mask counts only when the picture has no transparency of its own.
            return {'from': {**place, 'inferred': True} if place['mask'] and self.fallback_alpha else place}
        file, logical = getattr(getattr(self.obj, 'assets_file', None), 'place', (None, None))
        facts = {'from': {'bundle': file, 'game': logical, 'pathId': str(self.obj.path_id), 'maskId': str(mask.obj.path_id) if mask is not None and mask.obj is not None else None}}
        kind = getattr(self.obj.read(), 'm_TextureFormat', None)
        if kind is not None:
            from UnityPy.enums import TextureFormat
            facts['format'] = TextureFormat(kind).name
        return facts

    def write_png(self, output, shown=None):
        """Keep an already complete local PNG intact. A pack of expressions
        can otherwise spend most of its first open re-encoding the same PNGs.
        shown: the size of the picture in the lower left corner of a padded texture."""
        own = self.alpha is None or self.fallback_alpha and not use_mask(read_picture(self.file), True) if self.file is not None else False
        if own and self.file.suffix.lower() == '.png':
            from PIL import Image
            with Image.open(self.file) as image:
                if image.width * image.height > MAX_PIXELS or self.file.stat().st_size > MAX_LOOSE:
                    raise ValueError('Texture is too large')
                if image.format == 'PNG' and not image.is_animated:
                    shutil.copyfile(self.file, output)
                    return image.size
        picture = self.picture()
        if shown and shown != picture.size:
            picture = picture.crop((0, picture.height - shown[1], shown[0], picture.height))
        save_png(picture, output)
        return picture.size


def model_resources(relative, skeleton, atlases, replacements=None):
    """Use bound Mod pixels for the matching pages; keep the remaining parts
    from this very skeleton, including any split-alpha companion."""
    def part(obj, alpha=None):
        override = replacements.get(id(obj)) if replacements else None
        if override:
            page = Resource(override.name, override.source, file=override.file, alpha=override.alpha or alpha)
            # The original may use a separate mask while the Mod supplies full RGBA.
            page.fallback_alpha = page.alpha is not None and page.alpha.origin == 'game'
            return page
        return Resource(object_name(obj), relative, origin='game' if replacements else 'mod', obj=obj, alpha=alpha)
    return {'skeleton': part(skeleton),
            'atlases': [(part(atlas), [part(main, part(alpha) if alpha else None) for main, alpha in pages])
                        for atlas, pages in atlases]}


def stored(obj):
    """(width, height, format, first level) of a texture whose bytes can be shown as they are, or None."""
    data = obj.read()
    width, height, kind = data.m_Width, data.m_Height, int(getattr(data, 'm_TextureFormat', 0) or 0)
    if kind not in (BC7, RGBA32) or width * height > MAX_PIXELS:
        return None
    size = -(-width // 4) * -(-height // 4) * 16 if kind == BC7 else width * height * 4
    raw = data.get_image_data()
    return (width, height, kind, bytes(raw[:size])) if len(raw) >= size else None


def write_blocks(file, texture, shown=None):
    width, height, kind, data = texture
    header = json.dumps({'pictures': [{'width': width, 'height': height, 'mips': 1, 'format': kind, 'picture': list(shown or (width, height)), 'bytes': len(data)}]}).encode()
    with open(file, 'wb') as out:
        out.write(b'BCT1' + struct.pack('<I', len(header)) + header)
        out.write(lz4.block.compress(data, store_size=False))


def whole_texture(sprite):
    """(texture, mask, size shown) when a sprite is all of its texture, as illustrations are: the
    rectangle starts in the lower left corner and leaves out no more than the padding to blocks."""
    tree = sprite.read_typetree()
    rect, render = tree.get('m_Rect') or {}, tree.get('m_RD') or {}
    objects = getattr(getattr(sprite, 'assets_file', None), 'objects', None)
    if not objects or not rect or rect.get('x') or rect.get('y') or render.get('settingsRaw', 0) & 1 or (tree.get('m_SpriteAtlas') or {}).get('m_PathID'):
        return None
    pointers = [render.get(name) or {} for name in ('texture', 'alphaTexture')]
    if any(pointer.get('m_FileID') for pointer in pointers):
        return None
    texture, mask = (objects.get(pointer.get('m_PathID')) for pointer in pointers)
    if texture is None or texture.type.name != 'Texture2D' or (mask is None and pointers[1].get('m_PathID')):
        return None
    data = texture.read()
    scale = render.get('downscaleMultiplier') or 1.0
    shown = round(rect['width'] * scale), round(rect['height'] * scale)
    if not (0 <= data.m_Width - shown[0] < 4 and 0 <= data.m_Height - shown[1] < 4):
        return None
    return texture, mask, shown


class Files:
    """Writes into the folder of one item. With `blocks` the reader takes .bct files."""

    def __init__(self, blocks):
        self.blocks = blocks

    def texture(self, out, name, resource, shown=None):
        """One texture, with its separate mask as a file of its own (.bct) or in its alpha (.png)."""
        facts = resource.facts()
        if self.blocks and resource.file is None and not resource.fallback_alpha:
            mask = resource.alpha
            colour = stored(resource.obj)
            cover = stored(mask.obj) if colour and mask is not None and mask.file is None else None
            if colour and (mask is None or cover):
                write_blocks(out / (name + '.bct'), colour, shown)
                if cover:
                    write_blocks(out / (name + '.mask.bct'), cover)
                width, height = shown or colour[:2]
                return {'image': name + '.bct', 'mask': name + '.mask.bct' if cover else None, 'width': width, 'height': height, **facts}
        width, height = resource.write_png(out / (name + '.png'), shown)
        return {'image': name + '.png', 'mask': None, 'width': width, 'height': height, **facts}

    def model(self, out, skeleton, atlases, role, settings=None):
        """atlases: (atlas, its pages) in their order. Nothing is checked here: a file that is
        damaged is the reader's message."""
        settings = dict(settings or {})
        view = settings.pop('view', None)
        data = skeleton.data()
        script = 'skeleton.json' if data[:4096].removeprefix(b'\xef\xbb\xbf').lstrip()[:1] == b'{' else 'skeleton.skel'
        (out / script).write_bytes(data)
        rows, number, origins = [], 0, set()
        for index, (atlas, pages) in enumerate(atlases, 1):
            (out / f'atlas{index}.atlas').write_bytes(atlas.data())
            row = {'file': f'atlas{index}.atlas', 'pages': []}
            for page in pages:
                number += 1
                row['pages'].append({**self.texture(out, f'page{number}', page), 'origin': page.origin})
                origins.add(page.origin)
            rows.append(row)
        origin = {'skeleton': skeleton.origin, 'atlas': atlases[0][0].origin}
        (out / 'model.json').write_text(json.dumps({'version': 3, 'role': role, 'skeleton': script, 'atlases': rows, 'origins': origin, **({'view': view} if view else {}),
                                                    **({'settings': settings} if settings else {})}, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')
        return {'model': 'model.json', 'modelVersion': 3, 'origins': {**origin, 'pages': sorted(origins)}}


def sprite_canvas(sprite, alpha=None):
    """A sprite at its full rectangle: Unity packs sprites tightly and records the offset."""
    from PIL import Image
    data = sprite.read()
    # SpriteHelper merges alpha before cropping but assumes equal dimensions.
    # Give it the explicit pair in Unity's bottom-up orientation so it can
    # still handle the Sprite's own trim, rotation and mesh.
    render = data.m_RD
    if render.texture and render.alphaTexture and not data.m_SpriteAtlas and not data.m_AtlasTags:
        cache = data.assets_file._cache
        pair = (render.texture.path_id, render.alphaTexture.path_id)
        if pair not in cache:
            mask = Resource('', '', obj=render.alphaTexture)
            merged = Resource('', '', obj=render.texture, alpha=mask).picture()
            cache[pair] = merged.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    picture = data.image.convert('RGBA')
    tree = sprite.read_typetree()
    rect, offset = tree.get('m_Rect', {}), tree.get('m_RD', {}).get('textureRectOffset', {})
    width, height = round(rect.get('width', picture.width)), round(rect.get('height', picture.height))
    if (width, height) != picture.size and width * height <= MAX_PIXELS:
        canvas = Image.new('RGBA', (width, height))
        canvas.paste(picture, (round(offset.get('x', 0)), height - round(offset.get('y', 0)) - picture.height))
        picture = canvas
    if alpha:
        mask = Resource('', '', obj=alpha).picture().getchannel('R')
        picture.putalpha(mask if mask.size == picture.size else mask.resize(picture.size, Image.Resampling.BILINEAR))
    return picture
