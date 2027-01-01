from pathlib import Path
import sys
import unittest
import hashlib
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from PIL import Image
import quality
import stock
import compare_parts


class TextureQuality(unittest.TestCase):
    def test_large_preview_png_has_one_complete_stream_and_exact_rgba(self):
        import struct
        import zlib
        from preview import save_png

        # Odd width and a short last strip. Include invisible colours at the first
        # and last pixel, and a different alpha on every scanline boundary.
        size = (1031, 1021)
        count = size[0] * size[1] * 4
        data = bytearray((bytes(range(256)) * (count // 256 + 1))[:count])
        data[:4] = b'\xff\x00\x41\x00'
        data[-4:] = b'\x25\x08\x99\x00'
        page = Image.frombytes('RGBA', size, bytes(data))
        with tempfile.TemporaryDirectory() as path:
            file = Path(path) / 'page.png'
            save_png(page, file)
            with Image.open(file) as image:
                image.verify()  # CRCs of all chunks.
            with Image.open(file) as image:
                self.assertEqual((image.mode, image.size), ('RGBA', size))
                self.assertEqual(image.tobytes(), bytes(data))
            stream = zlib.decompressobj()
            with file.open('rb') as source:
                source.seek(8)
                while header := source.read(8):
                    length, kind = struct.unpack('>I4s', header)
                    payload = source.read(length)
                    source.seek(4, 1)
                    if kind == b'IDAT':
                        stream.decompress(payload)
            self.assertTrue(stream.eof)
            self.assertFalse(stream.unused_data)

    def test_large_page_fingerprints_preserve_invisible_colour_and_row_order(self):
        for mode in ('RGB', 'RGBA', 'P'):
            image = Image.new(mode, (1027, 1083))
            if mode == 'P':
                image.info['transparency'] = 1
                image.putpalette([0, 0, 0, 127, 35, 232])
            image.putpixel((1026, 1082), 1 if mode == 'P' else (5, 153, 87, 0)[:len(mode)])
            expected = hashlib.sha256(image.convert('RGBA').tobytes()).hexdigest()
            self.assertEqual(stock.pixels(image), '1027x1083:' + expected)

    def test_alpha_evidence_is_combined_across_strips(self):
        image = Image.new('RGBA', (1024, 1024), (0, 0, 0, 255))
        image.paste((0, 0, 0, 100), (0, 0, 25, 1))
        image.paste((0, 0, 0, 100), (0, 1023, 25, 1024))
        self.assertFalse(quality.has_straight_alpha(image))
        image.putpixel((0, 0), (117, 0, 0, 100))
        image.putpixel((0, 1023), (117, 0, 0, 100))
        self.assertTrue(quality.has_straight_alpha(image))
        # Most transparent pixels occur below the first strip.
        image.paste((0, 0, 0, 0), (0, 0, 1024, 1024))
        image.paste((9, 0, 0, 0), (0, 0, 1024, 10))
        self.assertFalse(quality.has_straight_alpha(image))
        image.paste((9, 0, 0, 0), (0, 1023, 1024, 1024))
        self.assertTrue(quality.has_straight_alpha(image))

    def test_rules_distinguish_skin_stage_and_both_facings(self):
        bundle = 'skinpack/char_4163_rosesa.ab'
        other = 'chararts/char_4163_rosesa.ab'
        skin = 'char_4163_rosesa_game#7'
        p = {'disabledParts': [bundle + '::battle::' + skin, other + '::illustration::char_4163_rosesa_2']}
        rule = quality.bundle_quality(p, bundle)
        for prefix in ('front_', 'back_'):
            self.assertFalse(quality.page_enabled(rule, prefix + skin + '[alpha].png'))
            self.assertTrue(quality.page_enabled(rule, prefix + 'char_4163_rosesa_summer#2.png'))
        self.assertTrue(quality.page_enabled(rule, 'build_' + skin + '.png'))
        self.assertFalse(quality.page_enabled(quality.bundle_quality(p, other), 'illust_char_4163_rosesa_2b.png'))
        self.assertTrue(quality.page_enabled(quality.bundle_quality(p, other), 'illust_char_4163_rosesa_1.png'))
        self.assertFalse(quality.bundle_quality({'disabledOperators': ['char_4163_rosesa']}, bundle))
        self.assertFalse(quality.bundle_quality({'enabled': False}, bundle))

    def test_report_both_facing_pages_and_masks_as_separate_files(self):
        with tempfile.TemporaryDirectory() as folder:
            def version(name, colour):
                Image.new('RGBA', (3, 3), colour).save(Path(folder) / name)
                return dict(source=folder, bindings=[dict(file=name, target=side + '_char_001_demo' + suffix)
                            for side in ('front', 'back') for suffix in ('.png', '[alpha].png')])
            diff, = compare_parts.run({'versions': [version('red.png', 'red'), version('blue.png', 'blue')]})['results']
            self.assertEqual(diff['different'], 4)
            self.assertEqual(len(diff['changes']), 4)
            self.assertTrue(diff['changes'][0]['name'].startswith('front_'))
            self.assertEqual([item['changed'] for item in diff['changes']], [9] * 4)

    def test_one_local_change_is_not_an_android_original(self):
        name = 'front_char_001_mock.png'
        ab = 'chararts/char_001_mock.ab'
        page = Image.new('RGBA', (2048, 2048), 'navy')
        stamp = stock.pixels(page)
        with patch('stock.index', return_value={stock.key(ab, name, stamp)}):
            self.assertTrue(stock.matches(ab, name, stamp))
            self.assertFalse(stock.matches('skinpack/char_001_mock.ab', name, stamp))
            page.putpixel((777, 819), (0, 0, 128, 254))
            self.assertFalse(stock.matches(ab, name, stock.pixels(page)))

    def test_a_changed_skeleton_keeps_its_companions_and_not_the_original_base(self):
        rows = [dict(resource=name, bundle='chararts/char_001_mock.ab', target=name, comparison='different')
                for name in ('front_char_001_mock.skel', 'front_char_001_mock.png', 'back_char_001_mock.png', 'build_char_001_mock.png')]
        stock.classify(rows, {r['target'] for r in rows[1:]})
        self.assertEqual([r['comparison'] for r in rows], ['different'] * 3 + ['identical'])

    def test_same_plate_and_one_retouched_pixel_in_a_companion(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            im = Image.new('RGBA', (512, 512), 'blue')
            im.save(base / 'art.png', compress_level=0)
            im.save(base / 'copy.png', compress_level=8)
            im.putpixel((6, 81), (0, 1, 255, 255))
            im.save(base / 'edit.png')
            def version(colour, small):
                return {'source': path, 'bindings': [
                    {'file': colour, 'target': 'illust_char_001_demo_2.png'},
                    {'file': small, 'target': 'illust_char_001_demo_2b.png'}]}
            result = compare_parts.run({'versions': [
                version('art.png', 'art.png'), version('copy.png', 'copy.png'), version('copy.png', 'edit.png')]})
            same, changed = result['results']
            self.assertEqual(same['different'], 0)
            self.assertTrue(changed['samePlate'])
            self.assertEqual(changed['changed'], 1)
            self.assertEqual(changed['bounds'], (6, 81, 7, 82))
            im.paste((43, 80, 180, 255), (151, 21, 166, 37))
            im.save(base / 'edit.png')
            diff = compare_parts.difference(base / 'copy.png', base / 'edit.png', True)
            self.assertIn('at', diff)
            self.assertNotIn('noise', diff)
