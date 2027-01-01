"""Mods taken apart from real bundle files, against a made-up installation of the game."""
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unity_fixture import ANDROID, WINDOWS, Bundle, atlas_text, drawing

from PIL import Image

import fsb5
import pictures
import worker
from pc_layout import RESOURCE_MANIFEST, clear_game_cache

OPERATOR = 'char_001_demo'
CHARARTS = f'chararts/{OPERATOR}.ab'
VOICE = 'audio/sound_beta_2/{}/' + OPERATOR + '.ab'


def tone(samples=800, seed=1):
    data = b''.join(struct.pack('<h', (index * seed * 37) % 20000 - 10000) for index in range(samples))
    return struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 36 + len(data), b'WAVE', b'fmt ', 16, 1, 1, 32000, 64000, 2, 16, b'data', len(data)) + data


class Setting(unittest.TestCase):
    """A game folder with made-up bundles, and a Mod."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP'))
        self.addCleanup(temporary.cleanup)
        self.addCleanup(clear_game_cache)
        clear_game_cache()
        self.root = Path(temporary.name).resolve()
        self.game = self.root / 'game/Arknights.exe'
        self.game.parent.mkdir()
        self.game.write_bytes(b'never executed')
        self.bundles = self.game.parent / 'Arknights_Data/StreamingAssets/AB/Windows'
        self.mod = self.root / 'mod'
        self.mod.mkdir()

    def arts(self, platform, *, plate=1, page=5, format='RGBA32', twins=(7, 8)):
        """An operator's bundle: an illustration, a chibi, and two textures of one name."""
        bundle = Bundle(CHARARTS, platform)
        art = bundle.texture(OPERATOR + '_1', drawing((128, 128), plate), format=format)
        page = bundle.texture(OPERATOR, drawing((64, 64), page), format=format)
        skeleton = bundle.model(OPERATOR, b'skeleton', atlas_text(OPERATOR, (64, 64)), [(page,)], holder='Front')
        same = [bundle.texture('Glow', drawing((32, 32), seed), format=format) for seed in twins]
        bundle.container(f'dyn/arts/characters/{OPERATOR}/illust_{OPERATOR}_1.prefab', art)
        bundle.container(f'dyn/battle/prefabs/skins/character/{OPERATOR}.prefab', skeleton, *same)
        return bundle

    def convert(self, **request):
        self.output = self.root / f'out{len(list(self.root.glob("out*")))}'
        return worker.run({'action': 'convert', 'source': str(self.mod), 'gamePath': str(self.game), 'output': str(self.output), **request})

    def document(self, folder='0'):
        return json.loads((self.output / folder / RESOURCE_MANIFEST).read_text('utf-8'))


class Convert(Setting):
    def test_only_what_the_mod_changes_is_written_with_the_path_ids_it_replaces(self):
        original = self.arts(WINDOWS, format='BC7').write(self.bundles / CHARARTS)
        # The file was renamed. Its logical path is inside.
        self.arts(ANDROID, plate=2, twins=(7, 9)).write(self.mod / 'my picture.dat')
        [made] = self.convert()['inputs']
        self.assertEqual((made['status'], made['bundles'], made['unmatched']), ('changed', [CHARARTS], 0))
        rows = {row['target']: row for row in self.document()['resources']}
        records = {str(record['pathId']): record for record in worker.bundle_records(original)[0] if not record.get('earlierName')}
        self.assertTrue(rows)
        for target, row in rows.items():
            self.assertEqual((records[row['pathId']]['target'], row['type'], row['bundle']), (target, 'Texture2D', CHARARTS))
        # BC7 is not lossless, so the unchanged ones differ a little. They are marked, not lost.
        self.assertIn(f'illust_{OPERATOR}_1.png', rows)
        plate = Image.open(self.output / '0' / rows[f'illust_{OPERATOR}_1.png']['file'])
        self.assertEqual(plate.convert('RGBA').tobytes(), drawing((128, 128), 2).tobytes())
        changed = [row for row in rows if '__id_' in row]
        self.assertEqual(len(changed), 1)
        # Bone and atlas data is equal and therefore left out.
        self.assertFalse([row for row in rows if row.endswith(('.skel', '.atlas'))])

    def test_an_unchanged_bundle_is_identical_and_a_foreign_one_unmatched(self):
        self.arts(WINDOWS).write(self.bundles / CHARARTS)
        self.arts(WINDOWS).write(self.mod / 'a.ab')
        other = Bundle('avg/imgs/other.ab', ANDROID)
        other.texture('cg', drawing((64, 64)), format='RGBA32')
        other.write(self.mod / 'b.ab')
        (self.mod / 'c.ab').write_bytes(b'UnityFS\0 broken')
        result = self.convert()
        self.assertEqual([item['status'] for item in result['inputs']], ['identical', 'unmatched', 'unreadable'])
        self.assertEqual(result['written'], 0)
        broken = result['inputs'][2]
        self.assertTrue(broken['error'] and broken['errorType'] and broken['where'])
        self.assertEqual(broken['code'], 'badBundle')

    def test_what_cannot_be_converted_says_why_and_which_file(self):
        self.arts(WINDOWS).write(self.bundles / CHARARTS)
        target = self.mod / f'illust_{OPERATOR}_1.png'
        for data, code in ((b'\x89PNG\r\n\x1a\nbroken', 'badPicture'), (b'no picture at all', 'badPicture')):
            target.write_bytes(data)
            [made] = self.convert()['inputs']
            self.assertEqual((made['status'], made['code'], made['file']), ('unreadable', code, target.name))
            self.assertNotIn(' at 0x', made['error'])

    def test_voices_bind_to_their_own_language_and_keep_their_bytes(self):
        game = Bundle(VOICE.format('voice'))
        for index in (1, 2):
            game.clip(f'CN_{index:03d}', b'FSB5' + bytes(60 + index))
        game.write(self.bundles / VOICE.format('voice'))
        mod = Bundle(VOICE.format('voice_cn'), ANDROID)
        own = {f'CN_{index:03d}': mod.clip(f'CN_{index:03d}', tone(seed=index)) for index in (1, 2)}
        mod.write(self.mod / 'voice_cn' / f'{OPERATOR}.ab')
        [made] = self.convert()['inputs']
        self.assertEqual((made['written'], made['unmatched'], made['bundles']), (2, 0, [VOICE.format('voice_cn')]))
        for row in self.document()['resources']:
            name = Path(row['target']).stem
            self.assertEqual((row['bundle'], row['type'], row['pathId']), (VOICE.format('voice_cn'), 'AudioClip', str(own[name])))
            self.assertEqual((self.output / '0' / row['file']).read_bytes(), tone(seed=int(name[-1])))

    def test_loose_pictures_and_recordings_become_bound_resources(self):
        self.arts(WINDOWS).write(self.bundles / CHARARTS)
        drawing((128, 128), 3, alpha=False).convert('RGB').save(self.mod / f'illust_{OPERATOR}_1.bmp')
        voices = self.mod / '语音'
        voices.mkdir()
        (voices / 'mod.ini').write_text(f'[mod]\ncharacter = {OPERATOR}\nvoice_group = voice_cn\n', 'utf-8')
        (voices / '001.wav').write_bytes(tone())
        [made] = self.convert()['inputs']
        rows = {row['target']: row for row in self.document()['resources']}
        self.assertEqual(sorted(rows), ['CN_001.wav', f'illust_{OPERATOR}_1.png'])
        self.assertEqual(rows['CN_001.wav']['bundle'], VOICE.format('voice_cn'))
        self.assertEqual(rows[f'illust_{OPERATOR}_1.png']['bundle'], CHARARTS)
        self.assertEqual(Image.open(self.output / '0' / rows[f'illust_{OPERATOR}_1.png']['file']).convert('RGBA').tobytes(), drawing((128, 128), 3, alpha=False).tobytes())
        # What was written binds by itself when it is converted again.
        self.mod = self.output / '0'
        again = self.convert()['inputs'][0]
        self.assertEqual(self.document()['resources'], list(rows.values()))
        self.assertEqual(again['written'], made['written'])

    def test_an_edit_package_changes_the_objects_it_names(self):
        original = self.arts(WINDOWS).write(self.bundles / CHARARTS)
        [record] = [record for record in worker.bundle_records(original)[0] if record['target'] == f'illust_{OPERATOR}_1.png']
        texture = record['object'].read()
        texture.set_image(drawing((128, 128), 9), target_format=4)
        raw = record['object'].save_typetree(texture)
        def text(value):
            return struct.pack('<H', len(value)) + value
        def package(kind):
            entry = struct.pack('<hBBiqiHiBBBB', kind, 1, 1, 0, record['pathId'], 28, 0xFFFF, 0, 0, 0, 0, 0) + struct.pack('<q', len(raw)) + raw
            assets = struct.pack('<hB', 4, 0) + text(b'CAB') + text(b'CAB') + struct.pack('<Bq', 1, 1) + entry
            return b'EMIP\0' + text(b'name') + text(b'') + text(b'') + struct.pack('<iB', 1, 1) + text(b'C:\\Games\\' + CHARARTS.replace('/', '\\').encode()) + struct.pack('<i', 1) + assets
        (self.mod / 'edit.emip').write_bytes(package(2))
        [made] = self.convert()['inputs']
        self.assertEqual((made['kind'], made['written'], made['unmatched']), ('emip', 1, 0))
        [row] = self.document()['resources']
        self.assertEqual((row['target'], row['pathId']), (f'illust_{OPERATOR}_1.png', str(record['pathId'])))
        self.assertEqual(Image.open(self.output / '0' / row['file']).convert('RGBA').tobytes(), drawing((128, 128), 9).tobytes())
        (self.mod / 'edit.emip').write_bytes(package(7))
        [made] = self.convert()['inputs']
        self.assertEqual((made['status'], made['code']), ('unreadable', 'badBundle'))

    def test_the_plan_and_the_chosen_copy_agree(self):
        self.arts(WINDOWS, format='BC7').write(self.bundles / CHARARTS)
        self.arts(ANDROID, plate=2).write(self.mod / f'{OPERATOR}.ab')
        request = {'source': str(self.mod), 'gamePath': str(self.game)}
        plan = worker.run(request)
        chosen = [row['id'] for row in plan['plans'] if row['resource'] in (f'illust_{OPERATOR}_1.png', f'front_{OPERATOR}.skel')]
        with self.assertRaisesRegex(ValueError, 'Select the resources'):
            worker.run({**request, 'output': str(self.root / 'none')})
        self.assertFalse((self.root / 'none').exists())
        copied = worker.run({**request, 'output': str(self.root / 'copy'), 'selectedIds': chosen})
        self.assertEqual((copied['plans'], copied['baselineFingerprint'], copied['written']), (plan['plans'], plan['baselineFingerprint'], 2))
        rows = json.loads((self.root / 'copy' / RESOURCE_MANIFEST).read_text('utf-8'))['resources']
        self.assertEqual(sorted(row['target'] for row in rows), [f'front_{OPERATOR}.skel', f'illust_{OPERATOR}_1.png'])


class Formats(unittest.TestCase):
    def test_pictures_are_recognised_by_content(self):
        import texture2ddecoder
        import etcpak
        image = drawing((32, 32), 4)
        blocks = etcpak.compress_bc7(image.tobytes(), 32, 32, None)
        expected = Image.frombytes('RGBA', (32, 32), texture2ddecoder.decode_bc7(blocks, 32, 32), 'raw', 'BGRA')
        up = b'KTXorientation\0S=r,T=u\0'
        keys = struct.pack('<I', len(up)) + up.ljust(-(-len(up) // 4) * 4, b'\0')
        ktx = b'\xabKTX 11\xbb\r\n\x1a\n' + struct.pack('<13I', 0x04030201, 0, 1, 0, 0x8E8C, 0x1908, 32, 32, 0, 0, 1, 1, len(keys)) + keys + struct.pack('<I', len(blocks)) + blocks
        ktx2 = b'\xabKTX 20\xbb\r\n\x1a\n' + struct.pack('<9I', 145, 1, 32, 32, 0, 0, 1, 1, 0) + struct.pack('<4I2Q', 0, 0, 0, 0, 0, 0) + struct.pack('<3Q', 104, len(blocks), len(blocks)) + blocks
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'page.bin'
            for data, wanted in ((ktx, expected.transpose(Image.Transpose.FLIP_TOP_BOTTOM)), (ktx2, expected)):
                file.write_bytes(data)
                self.assertEqual(pictures.read_picture(file).tobytes(), wanted.tobytes())
            for suffix in ('.png', '.webp', '.tga', '.dds'):
                image.save(file.with_suffix(suffix), **({'lossless': True, 'exact': True} if suffix == '.webp' else {}))
                self.assertEqual(pictures.read_picture(file.with_suffix(suffix)).tobytes(), image.tobytes(), suffix)
            file.write_bytes(b'\x13\xab\xa1\x5c\x04\x04\x02' + bytes(9) + bytes(16))
            with self.assertRaises(ValueError):
                pictures.read_picture(file)

    def test_pcm_banks_play_as_wav(self):
        samples = tone()[44:]
        head = struct.pack('<Q', (7 << 1) | (len(samples) // 2) << 34).ljust(16, b'\0')
        bank = b'FSB5' + struct.pack('<6I', 1, 1, len(head), 0, len(samples) + 16, 2) + bytes(32) + head + samples + bytes(16)
        self.assertEqual(fsb5.decode(bank), ('.wav', tone()))


if __name__ == '__main__':
    unittest.main()
