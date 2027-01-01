"""Enlarged pages: which pictures are enlarged, to what size, and under which key they are kept.

A build only takes what the store has. `enhance` and previews compute."""
import hashlib
import json
import math
import re
from dataclasses import dataclass

from PIL import Image

import engine as engines
import spine
import textures
from quality import has_straight_alpha
from texture_pairs import scaled

# Raise it when the same input gives another picture for a reason no other part of the key names.
ALGORITHM = 1
LARGEST = 4096
SMALLEST = 64
WORTHWHILE = 1.25
FACE = re.compile(r'\d+(?:\$\d+)?')


def role_of(bundle, target):
    """What a picture is, or None for one that is never enlarged: icons, effects, masks."""
    bundle, name = bundle.casefold(), target.casefold().removesuffix('.png')
    if not target.casefold().endswith('.png') or re.search(r'(?:\[alph[ae]\]|_alpha)$', name) or '__id_' in name:
        return None
    if bundle.startswith('avg/characters/'):
        return 'face' if FACE.fullmatch(name.split('__texture_')[-1]) else 'portrait'
    if bundle.startswith(('avg/imgs/', 'avg/images/', 'avg/bg/', 'avg/backgrounds/', 'arts/ui/homebackground/')):
        return 'picture'
    if bundle.startswith('arts/ui/namecardskin/'):
        return 'card'
    if not bundle.startswith(('chararts/', 'skinpack/', 'arts/dynchars/', 'charpack/', 'npcpack/')) or '__texture_' in name:
        return None
    if re.match(r'(?:sp_|entry_)?dyn_', name):
        return 'dynamic'
    if name.startswith(('front_', 'back_', 'build_', 'token_', 'trap_')):
        return 'chibi'
    if re.match(r'(?:(?:sp_)?illust_)?char_', name):
        return 'illustration'
    return None


# Pages of a model. Their atlas has to say how large they are meant to be, or the engine would take
# the texture's own size for it.
MODELS = ('chibi', 'dynamic')


def target_size(size):
    """Twice the size, at most 4096. None when that is not worth it."""
    width, height = size
    if min(size) < SMALLEST or max(size) > LARGEST / WORTHWHILE:
        return None
    factor = min(2.0, LARGEST / max(size))
    # Sides that are multiples of four need no padding.
    return tuple(max(4, round(side * factor / 4) * 4) for side in size)


def mips(size, to):
    """Levels down to about the size the game was made for."""
    return 1 + max(0, round(math.log2(max(to) / max(size))))


def regions_of(atlas, page=0):
    """The rectangles of a page of an atlas, for `regions`. Empty when the atlas is unusual."""
    try:
        parsed = spine.read_atlas(atlas if isinstance(atlas, str) else bytes(atlas).decode('utf-8-sig'))
    except (ValueError, UnicodeError):
        return ()
    found = set()
    for region in parsed['regions']:
        if region['page'] == page:
            width, height = (region['height'], region['width']) if region['rotate'] % 180 else (region['width'], region['height'])
            found.add(tuple(int(value) for value in (region['x'], region['y'], width, height)))
    return tuple(sorted(found))


def digest_of(regions):
    """What the areas of a page add to its key. An unusual atlas adds nothing."""
    return hashlib.sha256(json.dumps([list(area) for area in regions]).encode()).hexdigest() if regions else None


def input_of(role, size, digest, mask_digest=None, areas=None, *, split=False):
    """What a page is made from, whatever enlarges it."""
    return hashlib.sha256(json.dumps([role in MODELS, list(size), list(target_size(size)), digest, mask_digest, areas, bool(split)]).encode()).hexdigest()


def key_of(role, mode, size, digest, mask_digest=None, areas=None, *, split=False):
    given = input_of(role, size, digest, mask_digest, areas, split=split)
    return hashlib.sha256(json.dumps([ALGORITHM, textures.ENCODER, engines.MODELS[mode], mode, given]).encode()).hexdigest()


def enlarge(image, mode, engine, regions=()):
    """The enlarged picture. A premultiplied page stays premultiplied."""
    to = target_size(image.size)
    premultiplied = not has_straight_alpha(image)
    width, height = image.size
    inside = [area for area in regions if min(area) >= 0 and min(area[2:]) > 0 and area[0] + area[2] <= width and area[1] + area[3] <= height]
    result = engine.enlarge(image, mode=mode, premultiplied=premultiplied, regions=inside if len(inside) == len(regions) else ())
    if result.size != to:
        source = result if premultiplied else Image.frombytes('RGBA', result.size, result.convert('RGBa').tobytes())
        smaller = engines.limited(Image.merge('RGBA', [channel.resize(to, Image.Resampling.LANCZOS) for channel in source.split()]))
        result = smaller if premultiplied else Image.frombytes('RGBa', to, smaller.tobytes()).convert('RGBA')
    return result


def with_mask(image, mask):
    """Colour and separate coverage as one picture. The game keeps coverage in the red channel."""
    result = image.copy()
    result.putalpha(scaled(mask.getchannel('R'), image.size))
    return result


def finish(image, enlarged, split, workers=1):
    """The enlarged picture as textures: one, or colour and mask."""
    straight, levels = has_straight_alpha(image), mips(image.size, enlarged.size)
    if not split:
        return [textures.compress(enlarged, straight, mips=levels, workers=workers)]
    alpha = enlarged.getchannel('A')
    return [textures.compress(picture, False, mips=levels, workers=workers)
            for picture in (enlarged.convert('RGB').convert('RGBA'), Image.merge('RGBA', (alpha, alpha, alpha, Image.new('L', alpha.size, 255))))]


@dataclass
class Page:
    image: Image.Image
    size: tuple
    key: str
    computed: bool


def hd_page(image, role, mode='quality', digest=None, mask=None, mask_digest=None, store=None, compute=True, engine=None, regions=(), size=None):
    """One enlarged page for a preview, the very one the build uses. None when it is not enlarged,
    or not there and not to be computed. `image` may be a function, `size` then spares calling it."""
    if role is None or mode not in engines.MODELS:
        return None
    picture = None if callable(image) else image
    if size is None:
        picture = picture or image()
        size = picture.size
    if target_size(size) is None:
        return None
    key = key_of(role, mode, size, digest, mask_digest, digest_of(regions)) if digest else None
    found = store.get(key) if store and key else None
    if found:
        shown = textures.picture(found[0])
        return Page(shown, shown.size, key, False)
    if not compute:
        return None
    picture = picture or image()
    if mask is not None:
        picture = with_mask(picture, mask() if callable(mask) else mask)
    result = enlarge(picture, mode, engine or engines.shared(store.root.parent if store and store.root else None), regions)
    if store and store.root and key:
        store.put(key, finish(picture, result, False, workers=4))
    return Page(result, result.size, key, True)
