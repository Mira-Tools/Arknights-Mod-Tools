"""A preview asks for the enlarged page a build uses, found from what it shows."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_build import ART, OPERATOR, PAGE, Library, skeleton
from unity_fixture import atlas_text, drawing

from PIL import Image

import bundle_builder
import preview
import worker
from texture_store import MAGIC


class TextureRows(Library):
    def rows(self, pages, **fields):
        return worker.run({'action': 'texture-rows', 'runtime': str(self.runtime), 'gamePath': str(self.game), 'mode': 'quality', 'pages': pages, **fields})['rows']

    def test_rows_equal_those_of_a_build(self):
        # A page of the Mod with its own atlas, one of another shape than its sprite, and a file without a page.
        mods = [self.mod('art', {'illust.png': (drawing((256, 200), 4), OPERATOR, 'illust_char_001_test_1.png'), 'leaf.png': (drawing((64, 64), 7), OPERATOR, 'char_001_test__texture_leaf.png')}),
                self.mod('chibi', {'front.png': (drawing(PAGE, 5), OPERATOR, 'front_char_001_test.png'), 'front.atlas': (atlas_text('char_001_test', PAGE, 3).encode(), OPERATOR, 'front_char_001_test.atlas')})]
        built = {row['target']: row for row in self.build(mods)['missingTextures']}
        self.assertEqual(len(built), 2)
        pages = [{'bundle': OPERATOR, 'target': row['target'], 'source': {'file': str(self.library / mod['folder'] / row['file']), 'mask': None},
                  'atlas': str(self.library / 'chibi/front.atlas') if mod['id'] == 'chibi' else None, 'atlasPage': 0}
                 for mod in mods for row in mod['resources'] if row['file'].endswith('.png')]
        found = self.rows(pages)
        self.assertEqual([row and row['target'] for row in found], ['illust_char_001_test_1.png', None, 'front_char_001_test.png'])
        for row in filter(None, found):
            self.assertEqual({key: value for key, value in built[row['target']].items() if key != 'mod'}, {key: value for key, value in row.items() if key != 'available'})
            self.assertFalse(row['available'])
        self.assertEqual(self.rows(pages, mode='off'), [None] * 3)

    def test_own_pages_are_found_from_what_the_preview_writes(self):
        with patch.object(bundle_builder, 'bundle_assets', return_value={OPERATOR: (OPERATOR, [])}):
            built = {row['target']: row for row in self.build([], originalHD=True)['missingTextures']}
        request = {'source': str(self.originals / OPERATOR), 'gamePath': str(self.game), 'output': str(self.runtime / 'Preview'), 'blocks': True}
        items = preview.index(request)['items']
        written = preview.extract({**request, 'items': [item['id'] for item in items]})['results']
        model = next(result for result in written.values() if 'model' in result)
        folder = next(self.runtime / 'Preview' / name for name, result in written.items() if result is model)
        [page] = json.loads((folder / 'model.json').read_text('utf-8'))['atlases'][0]['pages']
        # Stored blocks go out as they are, and an illustration is its whole texture.
        self.assertEqual((page['image'], page['format'], page['mask']), ('page1.bct', 'BC7', None))
        self.assertEqual((folder / 'page1.bct').read_bytes()[:4], MAGIC)
        art = next(result for item, result in written.items() if next(one for one in items if one['id'] == item).get('category') == 'illustration')
        self.assertEqual((art['image'], art['width'], art['height']), ('image.bct', *ART))
        pages = [{'bundle': OPERATOR, 'target': target, 'source': shown['from']} for target, shown in (('front_char_001_test.png', page), ('illust_char_001_test_1.png', art))]
        for row in self.rows(pages):
            self.assertEqual({key: built[row['target']][key] for key in ('key', 'digests', 'source')}, {key: row[key] for key in ('key', 'digests', 'source')})
        # The same request without blocks gives pictures.
        plain = preview.extract({**request, 'blocks': False, 'output': str(self.runtime / 'Plain'), 'items': [item['id'] for item in items]})['results']
        self.assertTrue(all(result['image'] == 'image.png' for result in plain.values() if 'image' in result))


for name in [name for name in vars(Library) if name.startswith('test_')]:
    setattr(TextureRows, name, None)
del Library

if __name__ == '__main__':
    unittest.main()
