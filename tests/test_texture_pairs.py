"""Preview, game preparation, reload and diagnosis share the same mask semantics."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from texture_pairs import companions, normalized, stock_effect, STOCK_STAR


class TexturePairs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP'))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'mod'
        self.source.mkdir()
        self.colour = self.source / 'illust_char_002_amiya_2.png'
        self.mask = self.source / 'char_002_amiya__texture_char_002_amiya_2[alpha].png'
        Image.new('RGB', (4, 2), (98, 45, 23)).save(self.colour)
        image = Image.new('RGB', (2, 1))
        image.putdata([(0, 255, 255), (255, 0, 0)])
        image.save(self.mask)
        self.main = object()
        self.alpha = SimpleNamespace(read=lambda: SimpleNamespace(m_Width=2, m_Height=1))
        self.record = {'target': self.colour.name, 'object': self.main}
        self.bundle = 'chararts/char_002_amiya.ab'

    def test_old_mask_preserves_operator_stage_and_crop(self):
        def resource(file, mod='mod', bundle=self.bundle):
            return dict(file=file, key=normalized(file.name), mod=mod, bundle=bundle)
        items = [resource(self.mask), resource(self.colour)]
        self.assertEqual(companions(items), {self.colour: (self.mask, True)})
        for unrelated in [resource(self.mask, mod='other'), resource(self.mask, bundle='other.ab'),
                          resource(Path(self.mask.name.replace('_2[', '_2b['))), resource(Path('char_002_amiya_1[alpha].png'))]:
            self.assertFalse(companions([resource(self.colour), unrelated]))
        for suffix in ('[alpha]', '[alphe]', '_alpha'):
            page = Path('char_002_amiya_2' + suffix + '.png')
            self.assertEqual(companions([*items, resource(page)]), {self.colour: (page, False)})

    def test_only_the_stock_namecard_effect_is_eligible(self):
        for name in ('divinereverie', 'glazedgrace', 'other'):
            stem = '[uc]nc_as2025_' + name
            bundle = 'arts/ui/namecardskin/' + stem + '.ab'
            target = stem + '__texture_star_253.png'
            self.assertEqual(stock_effect(bundle, target, lambda: STOCK_STAR), name != 'other')
            self.assertFalse(stock_effect(bundle, target, lambda: 'edited'))
            self.assertFalse(stock_effect(bundle, stem + '__texture_bg.png', lambda: STOCK_STAR))
