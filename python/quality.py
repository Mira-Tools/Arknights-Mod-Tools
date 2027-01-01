"""Which pages the chosen quality concerns, and how a page stores its transparency."""
import ctypes
import re
from functools import lru_cache

from PIL import ImageChops

import native


def bundle_quality(settings, path):
    """Return only the switches capable of affecting this particular AB."""
    logical = path.lower()
    operator = re.search(r'char_\d+_[a-z0-9]+', logical)
    if settings.get('enabled') is False or (operator and operator[0] in settings.get('disabledOperators', ())):
        return False
    exclusions = []
    for key in settings.get('disabledParts', ()):
        owner, _, part = key.partition('::')
        if owner != logical:
            continue
        if not part or logical.startswith('arts/dynchars/'):
            return False
        exclusions.append(part)
    return sorted(exclusions) or True


def page_enabled(rule, target):
    if isinstance(rule, bool):
        return rule
    name = re.sub(r'\.(?:png|atlas|skel|json)$', '', target.lower())
    name = re.sub(r'(?:\[alph[ae]\]|_alpha)$', '', name)
    name = re.sub(r'(?:__atlas\d+)?__page\d+$|__atlas\d+$', '', name)
    name = name.split('__texture_')[-1]
    role = 'illustration'
    model = re.match(r'^(front|back|build)_(.+)$', name)
    if model:
        role = 'base' if model[1] == 'build' else 'battle'
        name = model[2]
    else:
        name = re.sub(r'^(?:sp_)?illust_', '', name)
        name = re.sub(r'_spb?$|(?<=\d)b$', '', name)
    def token(text):
        return text.replace('#', '_').replace('@', '_')
    for item in rule:
        kind, _, outfit = item.partition('::')
        if kind != role:
            continue
        # Default models sometimes reuse the internal name of another
        # operator. Their owning chararts AB still determines the switch.
        if model and re.fullmatch(r'char_\d+_[a-z0-9]+', outfit):
            return False
        if token(outfit) == token(name):
            return False
    return True


@lru_cache(maxsize=1)
def _count_page_alpha():
    library = native.library()
    if not library or not hasattr(library, 'count_page_alpha'):
        return None
    library.count_page_alpha.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_uint64)]
    library.count_page_alpha.restype = None
    return library.count_page_alpha


def has_straight_alpha(picture):
    """Whether a page keeps colour in its transparent texels (straight alpha) or is premultiplied.
    The materials do not tell: most say premultiplied, yet the game's base chibis, dynamic
    illustrations and some battle chibis are straight. Measured on the game's own pages, the
    texels a premultiplied page leaves fully transparent are black (at most 0.07% carry colour
    above 8, compression noise), those of a straight page are not (16% to 99%)."""
    # Apply both thresholds to the entire page. Only the temporary channels
    # and masks are local to a strip, including on multi-page illustrations.
    transparent = coloured = samples = over = 0
    rows = max(1, (256 * 1024) // max(1, picture.width))
    count = _count_page_alpha() if picture.mode == 'RGBA' else None
    if count:
        counts = (ctypes.c_uint64 * 4)()
    for top in range(0, picture.height, rows):
        bottom = min(top + rows, picture.height)
        strip = picture if rows >= picture.height else picture.crop((0, top, picture.width, bottom))
        if count:
            count(strip.tobytes(), strip.width * strip.height, counts)
            transparent, coloured, samples, over = counts
            if coloured > (transparent + (picture.height - bottom) * picture.width) // 100:
                return True
            continue
        r, g, b, a = strip.split()
        hist = a.histogram()
        partial = sum(hist[17:240])
        if not hist[0] and not partial:
            continue
        brightest = ImageChops.lighter(ImageChops.lighter(r, g), b)
        if hist[0]:
            transparent += hist[0]
            mask = a.point(lambda value: 255 if value == 0 else 0)
            coloured += sum(brightest.histogram(mask=mask)[9:])
            # Even if every remaining pixel is transparent black, the
            # full-page ratio can no longer fall below the threshold.
            if coloured > (transparent + (picture.height - bottom) * picture.width) // 100:
                return True
        # Some exporters clear all transparent pixels. Check the edges too:
        # in PMA RGB cannot exceed alpha, apart from compression noise.
        if partial:
            samples += partial
            mask = a.point(lambda value: 255 if 17 <= value <= 239 else 0)
            over += sum(ImageChops.subtract(brightest, a).histogram(mask=mask)[17:])
    return coloured > transparent // 100 or (samples >= 50 and over * 25 >= samples)
