"""What leaves the game or a Mod for an author, and what a Mod's skeleton lacks."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_convert import CHARARTS, OPERATOR, Setting, tone
from test_preview import skeleton
from unity_fixture import ANDROID, WINDOWS, Bundle, atlas_text, drawing

from PIL import Image

import audio
import worker
from pc_layout import RESOURCE_MANIFEST


class Export(Setting):
    def split(self, platform, seed=1):
        """A chibi whose page has its transparency in a second texture."""
        bundle = Bundle(CHARARTS, platform)
        picture = drawing((64, 64), seed)
        mask = Image.merge('RGB', [picture.getchannel('A')] * 3)
        page = bundle.texture(OPERATOR, picture.convert('RGB'), format='RGBA32')
        alpha = bundle.texture(OPERATOR + '[alpha]', mask, format='RGBA32')
        bundle.model(OPERATOR, skeleton(), atlas_text(OPERATOR, (64, 64)), [(page, alpha)], holder='Front')
        bundle.texture('Other', drawing((32, 32)), format='RGBA32')
        return bundle, picture

    def export(self, **request):
        self.output = self.root / f'export{len(list(self.root.glob("export*")))}'
        return worker.run({'action': 'export', 'gamePath': str(self.game), 'output': str(self.output), **request})

    def test_an_exported_part_imports_as_it_is(self):
        bundle, picture = self.split(WINDOWS)
        bundle.write(self.bundles / CHARARTS)
        made = self.export(bundle=CHARARTS, part=f'{CHARARTS}::battle::{OPERATOR}')
        self.assertEqual(sorted(file['target'] for file in made['files']), [f'front_{OPERATOR}{end}' for end in ('.atlas', '.png', '.skel')])
        # The mask is in the picture.
        self.assertEqual(Image.open(self.output / f'front_{OPERATOR}.png').convert('RGBA').tobytes(), picture.tobytes())
        self.mod = self.output
        [again] = self.convert()['inputs']
        self.assertEqual((again['status'], again['written'], again['unmatched'], again['bundles']), ('identical', 3, 0, [CHARARTS]))
        self.assertEqual({row['target']: row['pathId'] for row in self.document()['resources']},
                         {row['target']: row['pathId'] for row in json.loads((self.mod / RESOURCE_MANIFEST).read_text('utf-8'))['resources']})

    def test_a_version_is_completed_from_the_game(self):
        bundle, _ = self.split(WINDOWS)
        bundle.write(self.bundles / CHARARTS)
        drawing((64, 64), 5).save(self.mod / 'page.png')
        row = {'file': 'page.png', 'bundle': CHARARTS, 'target': f'front_{OPERATOR}.png'}
        made = self.export(source=str(self.mod), bindings=[row])
        self.assertEqual({file['target']: file['origin'] for file in made['files']}, {f'front_{OPERATOR}.png': 'mod', f'front_{OPERATOR}.atlas': 'game', f'front_{OPERATOR}.skel': 'game'})
        self.assertEqual((self.output / f'front_{OPERATOR}.png').read_bytes(), (self.mod / 'page.png').read_bytes())
        self.assertEqual(len(self.export(source=str(self.mod), bindings=[row], complete=False)['files']), 1)

    def test_sounds_of_the_game_become_playable_files(self):
        music = Bundle('audio/sound_beta_2/music/demo.ab')
        music.clip('m_demo', audio.bank(tone()[44:], 32000, 1))
        music.write(self.bundles / 'audio/sound_beta_2/music/demo.ab')
        self.export(bundle='audio/sound_beta_2/music/demo.ab')
        self.assertEqual((self.output / 'm_demo.wav').read_bytes(), tone())

    def test_a_skeleton_is_compared_with_the_one_the_game_plays(self):
        bundle, _ = self.split(WINDOWS)
        bundle.write(self.bundles / CHARARTS)
        (self.mod / 'same.skel').write_bytes(skeleton())
        (self.mod / 'other.skel').write_bytes(skeleton().replace(b'\x05Idle', b'\x05Move'))
        (self.mod / 'broken.skel').write_bytes(skeleton()[:-20])
        versions = [{'id': name, 'source': str(self.mod), 'bindings': [{'file': name + '.skel', 'bundle': CHARARTS, 'target': f'front_{OPERATOR}.skel'}]} for name in ('same', 'other', 'broken')]
        found = worker.run({'action': 'check-skeletons', 'gamePath': str(self.game), 'versions': versions})['versions']
        [same], [other], [broken] = (version['models'] for version in found)
        self.assertEqual((same['status'], broken['status']), ('same', 'unreadable'))
        self.assertEqual((other['status'], other['missingAnimations'], other['addedAnimations']), ('differs', ['Idle'], ['Move']))


if __name__ == '__main__':
    unittest.main()
