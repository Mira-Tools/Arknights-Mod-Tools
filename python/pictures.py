"""Picture files: the PNG writer of the worker, and the formats a Mod may bring that the game's
bundles are not made from. An import turns those into PNG."""
import ctypes
import io
import os
import struct
import zlib
from pathlib import Path

from PIL import Image, ImageOps

import native
from errors import Reason

MAX_PIXELS = 64 * 1024 * 1024
# Beside PNG. Pillow reads the first ones, the last three are read here.
OTHER_FORMATS = {'.jpg', '.jpeg', '.jfif', '.webp', '.bmp', '.tga', '.dds', '.astc', '.ktx', '.ktx2'}
THREADS = max(1, min(4, (os.cpu_count() or 2) // 2))
ASTC_BLOCKS = ((4, 4), (5, 4), (5, 5), (6, 5), (6, 6), (8, 5), (8, 6), (8, 8), (10, 5), (10, 6), (10, 8), (10, 10), (12, 10), (12, 12))


def png_bytes(image):
    """A lossless PNG. The compiled writer takes a quarter of the time Pillow's takes for the same size."""
    encode = native.function('encode_png', ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t))
    if image.mode == 'RGBA' and encode is not None and max(image.size) <= 32768:
        size = ctypes.c_size_t()
        picture = encode(image.tobytes(), *image.size, THREADS, ctypes.byref(size))
        if not picture:
            raise MemoryError('No memory for a picture')
        try:
            return ctypes.string_at(picture, size.value)
        finally:
            native.function('free_picture', None, ctypes.c_void_p)(picture)
    with io.BytesIO() as stream:
        image.save(stream, format='PNG', compress_level=1)
        return stream.getvalue()


def save_png(image, file):
    Path(file).write_bytes(png_bytes(image))


def checked_size(width, height):
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise Reason('pictureTooLarge', 'Texture is too large')


def blocks(kind, data, width, height, *block):
    import texture2ddecoder
    pixels = getattr(texture2ddecoder, 'decode_' + kind)(bytes(data), width, height, *block)
    return Image.frombytes('RGBA', (width, height), pixels, 'raw', 'BGRA')


def uncompressed(data, width, height, order, align=1):
    stride = -(-width * len(order) // align) * align
    if len(data) < stride * height:
        raise ValueError('The picture file ends early')
    return Image.frombytes(order[:3].replace('BGR', 'RGB') + order[3:], (width, height), bytes(data[:stride * height]), 'raw', order, stride)


def read_astc(data):
    width, height, depth = (int.from_bytes(data[at:at + 3], 'little') for at in (7, 10, 13))
    checked_size(width, height)
    if (data[4], data[5]) not in ASTC_BLOCKS or data[6] != 1 or depth != 1:
        raise ValueError('Unsupported ASTC file')
    return blocks('astc', data[16:], width, height, data[4], data[5])


def flipped(image, keys):
    """KTX files say which way up they are. Without a word the first row is the top one."""
    value = keys.get('KTXorientation', '')
    return image.transpose(Image.Transpose.FLIP_TOP_BOTTOM) if 'T=u' in value or value == 'ru' else image


def key_values(data, endian='<'):
    found, at = {}, 0
    while at + 4 <= len(data):
        size, = struct.unpack_from(endian + 'I', data, at)
        key, _, value = bytes(data[at + 4:at + 4 + size]).partition(b'\0')
        found[key.decode('utf-8', 'replace')] = value.rstrip(b'\0').decode('utf-8', 'replace')
        at += 4 + -(-size // 4) * 4
    return found


def read_ktx(data):
    endian = '<' if data[12:16] == b'\x01\x02\x03\x04' else '>'
    kind, _, form, internal, _, width, height, _, layers, faces, _, keys = struct.unpack_from(endian + '12I', data, 16)
    height = height or 1
    checked_size(width, height)
    if faces > 1 or layers > 1:
        raise ValueError('Unsupported KTX file')
    start = 64 + keys
    size, = struct.unpack_from(endian + 'I', data, start)
    body = data[start + 4:start + 4 + size]
    base = internal - 0x20 if 0x93D0 <= internal <= 0x93DD else internal
    if 0x93B0 <= base <= 0x93BD:
        image = blocks('astc', body, width, height, *ASTC_BLOCKS[base - 0x93B0])
    elif kind == 0x1401 and form in (0x1908, 0x1907, 0x80E1):
        image = uncompressed(body, width, height, {0x1908: 'RGBA', 0x1907: 'RGB', 0x80E1: 'BGRA'}[form], 4)
    else:
        name = {0x8D64: 'etc1', 0x9274: 'etc2', 0x9275: 'etc2', 0x9276: 'etc2a1', 0x9277: 'etc2a1', 0x9278: 'etc2a8', 0x9279: 'etc2a8',
                0x83F0: 'bc1', 0x83F1: 'bc1', 0x83F3: 'bc3', 0x8E8C: 'bc7', 0x8E8D: 'bc7'}.get(internal)
        if name is None:
            raise ValueError(f'Unsupported KTX format 0x{internal:X}')
        image = blocks(name, body, width, height)
    return flipped(image, key_values(data[64:64 + keys], endian))


def read_ktx2(data):
    form, _, width, height, depth, layers, faces, _, packing = struct.unpack_from('<9I', data, 12)
    height = height or 1
    checked_size(width, height)
    keys_at, keys = struct.unpack_from('<II', data, 56)
    start, size, _ = struct.unpack_from('<QQQ', data, 80)
    if depth > 1 or layers > 1 or faces > 1 or packing not in (0, 3):
        raise ValueError('Unsupported KTX2 file')
    body = data[start:start + size]
    if packing == 3:
        body = zlib.decompress(body)
    if 157 <= form <= 184:
        image = blocks('astc', body, width, height, *ASTC_BLOCKS[(form - 157) // 2])
    elif form in (37, 43, 44, 50, 23, 29):
        image = uncompressed(body, width, height, {37: 'RGBA', 43: 'RGBA', 44: 'BGRA', 50: 'BGRA', 23: 'RGB', 29: 'RGB'}[form])
    else:
        name = {131: 'bc1', 132: 'bc1', 133: 'bc1', 134: 'bc1', 137: 'bc3', 138: 'bc3', 145: 'bc7', 146: 'bc7',
                147: 'etc2', 148: 'etc2', 149: 'etc2a1', 150: 'etc2a1', 151: 'etc2a8', 152: 'etc2a8'}.get(form)
        if name is None:
            raise ValueError(f'Unsupported KTX2 format {form}')
        image = blocks(name, body, width, height)
    return flipped(image, key_values(data[keys_at:keys_at + keys]))


def read_picture(file):
    """The picture of a file in any format taken, as RGBA. The content decides, not the name."""
    file = Path(file)
    with file.open('rb') as stream:
        head = stream.read(16)
    for magic, read in ((b'\x13\xab\xa1\x5c', read_astc), (b'\xabKTX 11\xbb\r\n\x1a\n', read_ktx), (b'\xabKTX 20\xbb\r\n\x1a\n', read_ktx2)):
        if head.startswith(magic):
            if file.stat().st_size > 512 * 1024 * 1024:
                raise Reason('pictureTooLarge', 'Texture is too large')
            return read(memoryview(file.read_bytes())).convert('RGBA')
    with Image.open(file) as image:
        checked_size(*image.size)
        return ImageOps.exif_transpose(image).convert('RGBA')
