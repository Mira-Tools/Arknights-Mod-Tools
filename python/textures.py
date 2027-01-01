"""Pictures as the game stores its own: BC7, first row last, in the bundle's stream file."""
import math
from dataclasses import dataclass

import texture2ddecoder
from PIL import Image
from UnityPy.enums import TextureFormat

import kernels

# Part of every key of the texture store: raise it when the same picture gives other blocks.
ENCODER = 'bc7-1'
# A picture that loses more than this is written uncompressed. Real art lies above 35 dB.
LOWEST = 28.0
# Rows of blocks that are looked at for that.
ROWS = 32
BILINEAR, TRILINEAR = 1, 2


@dataclass
class Blocks:
    """A finished texture: all mip levels one after another."""
    width: int
    height: int
    mips: int
    data: bytes
    # The picture lies in the lower left corner. The rest repeats its edge.
    picture: tuple
    format: int = int(TextureFormat.BC7)

    @property
    def size(self):
        return self.width, self.height


def level_bytes(width, height, kind):
    return (-(-width // 4)) * (-(-height // 4)) * 16 if kind == TextureFormat.BC7 else width * height * 4


def chain_bytes(width, height, kind, levels=None):
    """Bytes of the first mip levels of a texture, or of all of them down to a single pixel."""
    return sum(level_bytes(max(1, width >> level), max(1, height >> level), kind) for level in range(levels or max(width, height).bit_length()))


def bytes_read(width, height, kind, levels):
    """What the game reads of a texture that is stored this way. Once there is more than one level it
    reads all of them, whatever m_MipCount says (Texture2D::UpdateFileTextureUploadInstruction), and
    a read that passes the end of the stream file leaves the picture empty."""
    return chain_bytes(width, height, kind, None if levels > 1 else 1)


def padded(image, step=4):
    """The picture with its right and upper edge repeated to sides that are multiples of `step`."""
    width, height = (-(-side // step) * step for side in image.size)
    if (width, height) == image.size:
        return image
    result = Image.new(image.mode, (width, height))
    top = height - image.height
    result.paste(image, (0, top))
    if top:
        result.paste(image.crop((0, 0, image.width, 1)).resize((image.width, top)), (0, 0))
    if width > image.width:
        result.paste(result.crop((image.width - 1, 0, image.width, height)).resize((width - image.width, height)), (image.width, 0))
    return result


def quality(image, data, straight):
    """What a decoder of others makes of some rows of the blocks, in dB. Decoding takes as long as
    encoding, and an encoder that fails does so everywhere."""
    width, height = image.size
    rows = range(0, height // 4, max(1, height // 4 // ROWS))
    shown = texture2ddecoder.decode_bc7(b''.join(data[row * width * 4:(row + 1) * width * 4] for row in rows), width, len(rows) * 4)
    source = Image.new('RGBA', (width, len(rows) * 4))
    for index, row in enumerate(rows):
        source.paste(image.crop((0, height - row * 4 - 4, width, height - row * 4)).transpose(Image.Transpose.FLIP_TOP_BOTTOM), (0, index * 4))
    return 10 * math.log10(255 ** 2 / max(1e-9, kernels.picture_error(source, Image.frombytes('RGBA', source.size, shown, 'raw', 'BGRA'), straight)))


def compress(image, straight, *, mips=1, workers=1):
    """A picture whose sides are multiples of four, or that may be padded."""
    whole = padded(image)
    data = kernels.encode_bc7(whole, straight, workers=workers)
    blocks = Blocks(*whole.size, 1, data, image.size)
    if quality(whole, data, straight) < LOWEST:
        return uncompressed(image)
    level = whole
    while blocks.mips < mips and min(level.size) >= 8:
        level = kernels.halve(level, straight)
        blocks.data += kernels.encode_bc7(padded(level), straight, workers=workers)
        blocks.mips += 1
    return blocks


def uncompressed(image):
    return Blocks(*image.size, 1, image.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes(), image.size, int(TextureFormat.RGBA32))


def picture(blocks):
    """The largest level as a picture, with its padding."""
    width, height = blocks.size
    if blocks.format == TextureFormat.RGBA32:
        image = Image.frombytes('RGBA', blocks.size, blocks.data[:width * height * 4])
    else:
        first = blocks.data[:width * height]
        image = Image.frombytes('RGBA', blocks.size, texture2ddecoder.decode_bc7(first, width, height), 'raw', 'BGRA')
    return image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)


def write(texture, blocks, streams):
    """Gives a Texture2D new contents. The object is complete when the streams are finished."""
    # The levels that are left out are zeros, which the game reads and never shows.
    data = blocks.data + bytes(max(0, bytes_read(*blocks.size, blocks.format, blocks.mips) - len(blocks.data)))
    texture.m_Width, texture.m_Height = blocks.size
    texture.m_TextureFormat, texture.m_MipCount = blocks.format, blocks.mips
    texture.m_CompleteImageSize = len(data)
    settings = texture.m_TextureSettings
    if blocks.mips > 1:
        settings.m_FilterMode = TRILINEAR
        # The levels are few. The game's texture quality must not drop the one that matters.
        if getattr(texture, 'm_IgnoreMasterTextureLimit', None) is not None:
            texture.m_IgnoreMasterTextureLimit = True
    elif settings.m_FilterMode == 0:
        settings.m_FilterMode = BILINEAR
    place = texture.m_StreamData
    if place and streams.holds(place.path):
        def placed(offset):
            place.offset, place.size = offset, len(data)
            texture.save()
        streams.replace(place.path, place.offset, place.size, data, placed)
    else:
        texture.image_data = data
        if place:
            place.path, place.offset, place.size = '', 0, 0
        texture.save()


def stored(texture):
    """The bytes a Texture2D shows, from the object or its stream."""
    data, kind = bytes(texture.get_image_data()), texture.m_TextureFormat
    if texture.m_MipCount > 1 and kind in (TextureFormat.BC7, TextureFormat.RGBA32):
        return data[:chain_bytes(texture.m_Width, texture.m_Height, kind, texture.m_MipCount)]
    return data
