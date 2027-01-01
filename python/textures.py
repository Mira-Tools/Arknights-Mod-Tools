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
    texture.m_Width, texture.m_Height = blocks.size
    texture.m_TextureFormat, texture.m_MipCount = blocks.format, blocks.mips
    texture.m_CompleteImageSize = len(blocks.data)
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
            place.offset, place.size = offset, len(blocks.data)
            texture.save()
        streams.replace(place.path, place.offset, place.size, blocks.data, placed)
    else:
        texture.image_data = blocks.data
        if place:
            place.path, place.offset, place.size = '', 0, 0
        texture.save()


def stored(texture):
    """The bytes a Texture2D shows, from the object or its stream."""
    return bytes(texture.get_image_data())
