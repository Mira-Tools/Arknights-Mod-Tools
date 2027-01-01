"""What enlarges a picture: ArkUpscale (native/upscale), or a stand-in for tests."""
import sys
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops

import upscaler

# Part of every key of the texture store.
MODELS = {'quality': 'swin_unet_v3_art_noise0', 'fast': 'artcnn_c4f32'}
MODES = {'quality': upscaler.QUALITY, 'fast': upscaler.FAST}


if getattr(sys, 'frozen', False):
    # The component keeps ArkUpscale beside the folder of the worker.
    upscaler.folder = lambda: Path(sys.executable).resolve().parents[1] / 'upscale'


class Unavailable(RuntimeError):
    """No device or no engine: nothing can be enlarged on this computer now."""


class Lanczos:
    """Stands in for the engine in tests."""
    id = 'lanczos'

    def enlarge(self, image, *, mode, premultiplied, regions=()):
        source = image if premultiplied else Image.frombytes('RGBA', image.size, image.convert('RGBa').tobytes())
        size = image.width * 2, image.height * 2
        result = Image.merge('RGBA', [channel.resize(size, Image.Resampling.LANCZOS) for channel in source.split()])
        return limited(result) if premultiplied else Image.frombytes('RGBa', size, limited(result).tobytes()).convert('RGBA')


def limited(image):
    """A premultiplied picture no brighter than its coverage."""
    alpha = image.getchannel('A')
    return Image.merge('RGBA', (*(ImageChops.darker(channel, alpha) for channel in image.split()[:3]), alpha))


class ArkUpscale:
    """Pictures go to ArkUpscale.exe through upscaler.py. A graphics driver that fails ends that
    program and not the worker; it is started again once for the page it failed on."""
    id = 'arkupscale'

    def __init__(self, cache=None):
        self.cache = cache
        self._start()

    def _start(self):
        try:
            started = upscaler.start(self.cache)
        except OSError as error:
            raise Unavailable(str(error)) from error
        if not started:
            raise Unavailable('No graphics device for ArkUpscale, or it is not part of these tools')

    def enlarge(self, image, *, mode, premultiplied, regions=()):
        width, height = image.size
        pixels = image.tobytes()
        for attempt in range(2):
            try:
                result = upscaler.enlarge(pixels, width, height, scale=2, mode=MODES[mode], alpha=upscaler.PREMULTIPLIED if premultiplied else upscaler.STRAIGHT, regions=regions)
                return Image.frombuffer('RGBA', (width * 2, height * 2), result, 'raw', 'RGBA', 0, 1)
            except upscaler.UpscaleError:
                server = upscaler._server
                if attempt or (server is not None and server.poll() is None):
                    raise
                upscaler.stop()
                self._start()

    def close(self):
        upscaler.stop()


@lru_cache(maxsize=1)
def shared(runtime=None):
    """The engine of this process."""
    return ArkUpscale(Path(runtime) / 'upscale-shaders.bin' if runtime else None)
