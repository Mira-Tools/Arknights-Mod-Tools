"""Picture functions of SpineScale.dll the build uses: BC7, mip levels, comparison."""
import ctypes
import os
from functools import lru_cache

from PIL import Image

import native


@lru_cache(maxsize=1)
def _bc7():
    """The encoder, or None on a processor without AVX2 and in runs without the native build."""
    supported = native.function('bc7_supported', ctypes.c_int)
    if supported is None or not supported():
        return None
    return native.function('bc7_encode', ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t, ctypes.c_int, ctypes.c_int,
                           ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int)


def threads():
    """Half the logical processors leaves the machine responsive."""
    return max(1, (os.cpu_count() or 2) // 2)


def encode_bc7(image, straight, *, level=1, workers=1):
    """BC7 blocks of an RGBA picture whose sides are multiples of four, first row last, as Unity
    stores it. `straight` pictures may change colours nobody sees."""
    width, height = image.size
    encode = _bc7()
    if encode is None:
        import etcpak
        return etcpak.compress_bc7(image.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes(), width, height, None)
    raw = image.tobytes()
    blocks = bytearray(width * height)
    last = ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p).value + width * 4 * (height - 1)
    if not encode(last, -width * 4, width, height, (ctypes.c_char * len(blocks)).from_buffer(blocks), level, int(straight), workers):
        raise ValueError('Texture compression failed')
    return bytes(blocks)


def halve(image, straight):
    """The next mip level."""
    size = max(1, image.width // 2), max(1, image.height // 2)
    kernel = native.function('halve_picture', None, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    if kernel is None or image.width % 2 or image.height % 2:
        source = image.convert('RGBa') if straight else image
        return source.resize(size, Image.Resampling.BOX).convert('RGBA')
    out = ctypes.create_string_buffer(size[0] * size[1] * 4)
    kernel(image.tobytes(), *image.size, out, int(straight))
    return Image.frombuffer('RGBA', size, out, 'raw', 'RGBA', 0, 1)


def picture_error(first, second, straight):
    """Mean squared error per channel of what is visible."""
    pixels = first.width * first.height
    kernel = native.function('picture_error', ctypes.c_uint64, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int)
    if kernel is not None:
        return kernel(first.tobytes(), second.tobytes(), pixels, int(straight)) / (pixels * 4)
    from PIL import ImageChops, ImageStat
    if straight:
        first, second = (Image.frombytes('RGBA', im.size, im.convert('RGBa').tobytes()) for im in (first, second))
    return sum(ImageStat.Stat(ImageChops.difference(first, second)).sum2) / (pixels * 4)
