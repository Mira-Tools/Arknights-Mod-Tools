import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import preview_groups


class PreviewGroups(unittest.TestCase):
    def test_strip_histogram_includes_last_row_and_transparent_pixels(self):
        from PIL import ImageChops as chops
        size = (1001, 511)
        left = Image.new('RGBA', size, (155, 25, 1, 0))
        right = Image.new('RGBA', size, (53, 72, 9, 255))
        left.paste((144, 23, 66, 199), (0, 261, 1001, 511))
        left.putpixel((1000, 510), (255, 254, 170, 227))
        coverage = chops.darker(left.getchannel('A'), right.getchannel('A'))
        a, b = [chops.multiply(im.convert('RGB'), coverage.convert('RGB')) for im in (left, right)]
        expected = preview_groups._max_rgb(chops.difference(a, b)).histogram()
        self.assertEqual(preview_groups._visible_histogram(left, right, coverage), expected)

    def test_each_page_is_hashed_once_per_group_request(self):
        with tempfile.TemporaryDirectory() as folder:
            entries = []
            for i in range(4):
                path = Path(folder) / f'{i}.png'
                Image.new('RGBA', (64, 64), (i * 50, 0, 0, 255)).save(path)
                entries.append(dict(source=folder, bindings=[dict(file=path.name, target='char_test.png')]))
            request = dict(kind='illustration', versions=entries)
            with patch.object(preview_groups, '_signature', wraps=preview_groups._signature) as digest:
                self.assertEqual(preview_groups.group(request)['groups'], [])
                self.assertEqual(digest.call_count, len(entries))
            (Path(folder) / '1.png').write_bytes((Path(folder) / '0.png').read_bytes())
            self.assertEqual(preview_groups.group(request)['groups'], [
                dict(base=0, others=[dict(index=1, match='same')])])

    def test_mask_fringe_does_not_hide_local_repaint(self):
        a = Image.new('RGBA',(1024,1024),(90,80,60,255))
        b = Image.new('RGBA',a.size,(91,81,60,255))
        b.paste((91,81,60,170),(0,0,10,1024))
        self.assertEqual(preview_groups._match(a,b,False,False),'coverage')
        b.paste((150,96,20,255),(440,520,448,528))
        self.assertIsNone(preview_groups._match(a,b,False,False))

    def test_detailed_paintings_with_more_quantisation_noise(self):
        original = Image.new('RGBA', (256,256), (94,113,205,255))
        compressed = original.copy()
        compressed.putdata([(97 if i%2 else 91, 113, 205, 255) for i in range(256*256)])
        self.assertEqual(preview_groups._match(original,compressed,False,False), 'near')
        self.assertIsNone(preview_groups._match(original,compressed,False,True))
        compressed.paste((122,101,210,255),(125,123,135,133))
        self.assertIsNone(preview_groups._match(original,compressed,False,False))

    def test_fold_visible_colour_but_keep_tiny_repair_and_animation(self):
        with tempfile.TemporaryDirectory() as folder:
            def version(index, image, script):
                path = Path(folder)/str(index)
                path.mkdir()
                image.save(path/'dyn_illust_test.png')
                (path/'dyn_illust_test.skel').write_bytes(script)
                Image.new('RGB',(8,8),(index*60,0,0)).save(path/'dyn_portrait_test.png')
                return dict(source=str(path),bindings=[dict(file=f.name,target=f.name) for f in path.iterdir()])
            first = Image.new('RGBA',(256,256),(113,49,220,255))
            other = Image.new('RGBA',first.size,(112,50,220,255))
            edited = other.copy()
            edited.paste((128,40,50,255), (125,123,130,128))
            entries = [version(i,x,s) for i,(x,s) in enumerate(
                [(first,b'one'),(other,b'one'),(edited,b'one'),(other,b'two')])]
            self.assertEqual(preview_groups.group(dict(kind='dynamic',versions=entries))['groups'],
                             [dict(base=0,others=[dict(index=1,match='near')])])
