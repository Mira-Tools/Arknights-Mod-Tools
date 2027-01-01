"""The upscaler on the processor, through its server, as the bundle worker uses it. Build it first: node tools/upscale.cjs"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import upscaler


def drawing(size, seed=0):
    """Premultiplied line art on transparent ground, drawn at eight times its size."""
    w, h = size
    art = Image.new('RGBA', (w * 8, h * 8))
    draw = ImageDraw.Draw(art)
    for i, colour in enumerate(((224, 96, 64), (64, 128, 224), (240, 208, 96))):
        x, y = (i * 23 + 9 + seed * 7) % (w - 30), (i * 17 + 6 + seed * 5) % (h - 26)
        draw.ellipse([x * 8, y * 8, (x + 30) * 8, (y + 24) * 8], fill=(*colour, 255), outline=(24, 16, 32, 255), width=12)
        draw.line([(x * 8, (h - 4) * 8), ((w - x) * 8, 3 * 8)], fill=(20, 20, 28, 255), width=9 + 4 * i)
    return art.convert('RGBa')


def shrink(art, factor):
    small = Image.merge('RGBA', [c.reduce(factor) for c in Image.frombytes('RGBA', art.size, art.tobytes()).split()])
    return small


def error(a, b):
    return sum(ImageStat.Stat(ImageChops.difference(a, b)).sum2) / (a.width * a.height * 4)


@unittest.skipUnless((upscaler.folder() / 'ArkUpscale.exe').is_file(), 'ArkUpscale is not built')
class Upscale(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop('ARK_UPSCALE_PIPE', None)
        assert upscaler.start(device='cpu')
        cls.addClassCleanup(upscaler.stop)

    def enlarge(self, image, **options):
        options = {'alpha': upscaler.PREMULTIPLIED, **options}
        scale = options.get('scale', 2)
        data = upscaler.enlarge(image.tobytes(), *image.size, **options)
        return Image.frombytes('RGBA', (image.width * scale, image.height * scale), bytes(data))

    def test_quality(self):
        art = drawing((96, 64))
        small, truth = shrink(art, 8), shrink(art, 4)
        plain = Image.merge('RGBA', [c.resize(truth.size, Image.Resampling.LANCZOS) for c in small.split()])
        for mode, gain in ((upscaler.QUALITY, 4), (upscaler.FAST, 2.5)):
            with self.subTest(mode=mode):
                seen = []
                large = self.enlarge(small, mode=mode, progress=seen.append)
                self.assertGreater(error(plain, truth), gain * error(large, truth))
                self.assertEqual(seen[-1], 100)
                # The grid stays where it was and tones do not drift.
                back = Image.merge('RGBA', [c.reduce(2) for c in large.split()])
                self.assertLess(max(ImageStat.Stat(ImageChops.difference(back, small)).mean), 1)
                r, g, b, a = large.split()
                self.assertIsNone(ImageChops.subtract(ImageChops.lighter(ImageChops.lighter(r, g), b), a).getbbox(), 'colour above coverage')
                # A texel whose neighbours are all empty, or all solid, stays so.
                near = small.getchannel('A')
                from PIL import ImageFilter
                empty = near.filter(ImageFilter.MaxFilter(3)).point(lambda v: 255 if v == 0 else 0).resize(a.size, Image.Resampling.NEAREST)
                solid = near.filter(ImageFilter.MinFilter(3)).point(lambda v: 255 if v == 255 else 0).resize(a.size, Image.Resampling.NEAREST)
                self.assertEqual(ImageStat.Stat(a, empty).extrema[0][1], 0)
                self.assertEqual(ImageStat.Stat(a, solid).extrema[0][0], 255)

    def test_regions_do_not_see_each_other(self):
        regions = [(0, 0, 48, 40), (49, 0, 48, 40)]
        results = []
        for neighbour in (1, 2):
            page = Image.new('RGBA', (98, 40))
            page.paste(shrink(drawing((48, 40)), 8), (0, 0))
            page.paste(shrink(drawing((48, 40), neighbour), 8), (49, 0))
            results.append(self.enlarge(page, mode=upscaler.FAST, regions=regions))
        box = (0, 0, 96, 80)
        self.assertEqual(results[0].crop(box).tobytes(), results[1].crop(box).tobytes())

    def test_rejects(self):
        with self.assertRaises(upscaler.UpscaleError):
            self.enlarge(Image.new('RGBA', (8, 8)), scale=3)
        self.assertEqual(self.enlarge(Image.new('RGBA', (8, 8)), scale=4).size, (32, 32))


if __name__ == '__main__':
    unittest.main()
