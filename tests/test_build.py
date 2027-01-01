"""Builds from end to end on real bundles with made-up content."""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import unity_fixture as fixture
from unity_fixture import Bundle, atlas_text, drawing

import UnityPy
from PIL import Image

import audio
import bundle_builder
import engine
import hd
import kernels
import pc_layout
import textures
import worker
from texture_store import TextureStore

ART, PAGE = (256, 256), (128, 128)


def skeleton(version='3.8.99'):
    from spine_binary import write_skeleton
    return write_skeleton(MODEL, version)


MODEL = {'skeleton': {'hash': 'h', 'spine': '3.8.99', 'x': 0, 'y': 0, 'width': 10, 'height': 10}, 'bones': [{'name': 'root'}],
         'slots': [{'name': 'slot', 'bone': 'root', 'attachment': 'part0'}],
         'skins': [{'name': 'default', 'attachments': {'slot': {'part0': {'type': 'region', 'width': 8, 'height': 8}}}}],
         'animations': {'Idle': {'bones': {'root': {'rotate': [{'time': 0, 'angle': 0}, {'time': 1, 'angle': 5}]}}}}}
OPERATOR, VOICE = 'chararts/char_001_test.ab', 'audio/sound_beta_2/voice/char_001_test.ab'


class Library(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.game, self.runtime, self.library = root / 'game/Arknights.exe', root / 'Runtime', root / 'Mods'
        self.game.parent.mkdir()
        self.game.write_bytes(b'never executed')
        self.runtime.mkdir()
        self.library.mkdir()
        self.originals = self.game.parent / 'Arknights_Data/StreamingAssets/AB/Windows'
        self.art, self.page = drawing(ART, 1), drawing(PAGE, 2)
        self.operator(OPERATOR).write(self.originals / OPERATOR)
        voice = Bundle(VOICE)
        for index in range(1, 4):
            voice.clip(f'CN_{index:03}', bytes([index]) * 4000)
        voice.write(self.originals / VOICE)
        pc_layout.clear_game_cache()
        self.addCleanup(pc_layout.clear_game_cache)
        self.mods = []

    def operator(self, name):
        bundle = Bundle(name)
        painting = bundle.texture('char_001_test_1', self.art)
        self.sprite = bundle.sprite('char_001_test_1', painting, ART, visible=(60, 60, 100, 120))
        bundle.container('dyn/arts/char_001_test/illust_char_001_test_1.prefab', self.sprite, painting)
        page = bundle.texture('char_001_test', self.page)
        bundle.model('char_001_test', skeleton(), atlas_text('char_001_test', PAGE), [(page,)], holder='Front')
        self.other = bundle.texture('leaf', drawing((64, 64), 3))
        self.ids = {'painting': painting, 'page': page}
        return bundle

    def list_originals(self):
        """The game's own list of its files, as they are now."""
        import hashlib
        rows = [{'name': file.relative_to(self.originals).as_posix(), 'hash': 'h', 'md5': hashlib.md5(file.read_bytes()).hexdigest(), 'abSize': file.stat().st_size} for file in self.originals.rglob('*.ab')]
        (self.originals / 'hot_update_list.json').write_text(json.dumps({'versionId': '1', 'abInfos': rows}), encoding='utf-8')
        pc_layout.clear_game_cache()

    def mod(self, name, files, *, folder=None):
        """A Mod folder and its row in a request: {file: (content, bundle, target)}."""
        place = self.library / (folder or name)
        place.mkdir(parents=True, exist_ok=True)
        rows = []
        for file, (content, bundle, *more) in files.items():
            if isinstance(content, Image.Image):
                content.save(place / file)
            else:
                (place / file).write_bytes(content)
            rows.append({'file': file, **({'bundle': bundle} if bundle else {}), **({'target': more[0]} if more else {})})
        return {'id': name, 'folder': folder or name, 'resources': rows}

    def request(self, mods, **fields):
        return {'action': 'build-bundles', 'runtime': str(self.runtime), 'gamePath': str(self.game), 'library': str(self.library), 'mods': mods,
                'output': str(self.runtime / 'PC-Bundles'), 'buildWorkers': 1, 'skipUnboundMods': True, **fields}

    def build(self, mods, **fields):
        result = bundle_builder.build_bundles(self.request(mods, **fields))
        if not fields.get('patch') and not fields.get('dryRun'):
            # As the manager does after a build of the library.
            (self.runtime / 'PC-Bundles/bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': result['bundles']}), encoding='utf-8')
            (self.runtime / 'PC-Bundles/bundle-index.partial.jsonl').unlink(missing_ok=True)
        return result

    def objects(self, result, logical=OPERATOR, root=None):
        entry = next(entry for entry in result['bundles'] if entry['logical'] == logical)
        env = UnityPy.load(((root or self.runtime / 'PC-Bundles') / entry['replacement']).read_bytes())
        return {obj.path_id: obj for obj in env.objects}

    def painting(self, seed=9, size=ART):
        return self.mod('art', {'illust.png': (drawing(size, seed), OPERATOR, 'illust_char_001_test_1.png')})

    def test_a_painting_is_stored_as_the_game_stores_its_own_and_shown_whole(self):
        mod = self.painting(size=(510, 510))
        result = self.build([mod])
        self.assertEqual((result['bundleCount'], result['skippedMods']), (1, []))
        objects = self.objects(result)
        texture = objects[self.ids['painting']].read()
        self.assertEqual((texture.m_Width, texture.m_Height, texture.m_TextureFormat, texture.m_MipCount), (512, 512, 25, 1))
        self.assertTrue(texture.m_StreamData.path.startswith('archive:/'))
        with Image.open(self.library / 'art/illust.png') as source:
            shown = textures.picture(textures.Blocks(512, 512, 1, textures.stored(texture), (510, 510))).crop((0, 2, 510, 512))
            self.assertLess(kernels.picture_error(source.convert('RGBA'), shown, True), 8)
        tree = objects[self.sprite].read_typetree()
        render = tree['m_RD']
        self.assertEqual(render['textureRect'], {'x': 0.0, 'y': 0.0, 'width': 256.0, 'height': 256.0})
        # What the engine computes: rectangle, texel size and multiplier give the picture without its padding.
        self.assertAlmostEqual(render['textureRect']['width'] / texture.m_Width * render['downscaleMultiplier'], 510 / 512, places=6)
        self.assertEqual((tree['m_Rect']['width'], tree['m_PixelsToUnits'], render['m_VertexData']['m_VertexCount']), (256.0, 100.0, 4))
        # Everything else is the game's.
        original = {obj.path_id: obj for obj in UnityPy.load((self.originals / OPERATOR).read_bytes()).objects}
        self.assertEqual(objects.keys(), original.keys())
        self.assertEqual(textures.stored(objects[self.other].read()), textures.stored(original[self.other].read()))

    def test_blocks_do_not_depend_on_the_number_of_threads(self):
        picture = drawing((508, 260), 4)
        self.assertEqual(len({kernels.encode_bc7(picture, True, workers=workers) for workers in (1, 3, 8, 80)}), 1)

    def test_only_what_changed_is_built_and_a_version_comes_back_without_a_build(self):
        first, second = self.painting(1), self.mod('chibi', {'front.png': (drawing(PAGE, 5), OPERATOR, 'front_char_001_test.png')})
        self.build([first])
        again = self.build([first])
        self.assertEqual((again['reusedBundleCount'], again['filesRead'], again['rebuildReasons']), (1, 0, {}))
        both = self.build([first, second])
        self.assertEqual((both['reusedBundleCount'], both['rebuildReasons'], both['variants']['kept']), (0, {'inputsChanged': 1}, 1))
        back = self.build([first])
        self.assertEqual((back['reusedBundleCount'], back['variants']), (1, {'taken': 1, 'kept': 1}))
        self.assertEqual(back['bundles'][0]['replacementSha256'], again['bundles'][0]['replacementSha256'])
        # Filing a Mod differently is no change of its bundles.
        os.rename(self.library / 'art', self.library / 'moved')
        moved = self.build([{**first, 'id': 'other', 'folder': 'moved'}])
        self.assertEqual((moved['reusedBundleCount'], moved['bundles'][0]['inputs']), (1, ['other/illust.png']))
        self.assertEqual(self.build([])['bundleCount'], 0)

    def test_library_build_reads_and_writes_only_what_changed(self):
        other = OPERATOR.replace('001', '002')
        self.operator(other).write(self.originals / other)
        pc_layout.clear_game_cache()
        mods = [self.painting(1), self.mod('second', {'illust.png': (drawing(ART, 2), other, 'illust_char_001_test_1.png')})]
        self.build(mods)
        file = self.runtime / 'PC-Bundles/bundles' / OPERATOR
        before = file.stat()
        drawing(ART, 3).save(self.library / 'second/illust.png')
        result = self.build(mods)
        # The changed picture is read to be hashed. The bundle of the other Mod is not touched at all.
        self.assertEqual((result['filesRead'], result['reusedBundleCount'], result['bundleCount']), (1, 1, 2))
        after = file.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_nlink), (after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink))
        # Originals are known by name from now on, also after the build folder is gone.
        with unittest.mock.patch('names_index.describe', side_effect=AssertionError):
            self.assertEqual(self.build(mods, dryRun=True)['bundleCount'], 2)

    def test_a_stopped_build_is_continued(self):
        other = OPERATOR.replace('001', '002')
        self.operator(other).write(self.originals / other)
        pc_layout.clear_game_cache()
        mods = [self.painting(1), self.mod('second', {'illust.png': (drawing(ART, 2), other, 'illust_char_001_test_1.png')})]
        make = bundle_builder.make_bundle

        def stops(task):
            if task['relative'] == other:
                raise KeyboardInterrupt
            return make(task)
        with unittest.mock.patch.object(bundle_builder, 'make_bundle', stops), self.assertRaises(KeyboardInterrupt):
            self.build(mods)
        self.assertFalse((self.runtime / 'PC-Bundles/manifest.tsv').exists())
        self.assertEqual((self.build(mods)['reusedBundleCount'], self.build(mods)['reusedBundleCount']), (1, 2))

    def test_the_masks_of_the_game_and_of_a_mod_meet_in_every_combination(self):
        bundle = Bundle(OPERATOR)
        colour, mask = bundle.texture('char_001_test', drawing(PAGE, 2, alpha=False)), bundle.texture('char_001_test[alpha]', drawing(PAGE, 2).getchannel('A').convert('RGBA'))
        bundle.model('char_001_test', skeleton(), atlas_text('char_001_test', PAGE), [(colour, mask)], holder='Front')
        bundle.write(self.originals / OPERATOR)
        pc_layout.clear_game_cache()
        opaque, cover = drawing(PAGE, 8, alpha=False), drawing((64, 64), 8).getchannel('A').convert('RGBA')
        whole = drawing(PAGE, 8)
        front = 'front_char_001_test'

        def shown(path_id, result):
            data = self.objects(result)[path_id].read()
            return textures.picture(textures.Blocks(data.m_Width, data.m_Height, 1, textures.stored(data), (data.m_Width, data.m_Height)))
        apart = self.build([self.mod('apart', {'a.png': (opaque, OPERATOR, front + '.png'), 'b.png': (cover, OPERATOR, front + '[alpha].png')})])
        self.assertEqual((shown(colour, apart).size, shown(mask, apart).size), (PAGE, (64, 64)))
        self.assertLess(kernels.picture_error(shown(mask, apart), cover, False), 8)
        # A picture with its own coverage fills both textures of the game.
        own = self.build([self.mod('own', {'a.png': (whole, OPERATOR, front + '.png')})])
        self.assertLess(kernels.picture_error(shown(mask, own).getchannel('R').convert('RGBA'), whole.getchannel('A').convert('RGBA'), False), 8)
        # A mask alone changes only the mask.
        alone = self.build([self.mod('alone', {'b.png': (cover, OPERATOR, front + '[alpha].png')})])
        self.assertEqual(alone['bundles'][0]['resources'], [front + '[alpha].png'])
        # Enlarged, both come from one page.
        self.assertEqual([(row['split'], row['role']) for row in own['missingTextures']], [(True, 'chibi')])

    def test_a_mask_the_game_uses_in_two_ways_is_replaced_when_the_mod_brings_its_own(self):
        bundle = self.operator(OPERATOR)
        half, mask = bundle.texture('half', drawing(PAGE, 5, alpha=False)), bundle.texture('half[alpha]', drawing(PAGE, 5).getchannel('A').convert('RGBA'))
        # One material uses the mask, another shows the same colour without it.
        bundle.container('dyn/arts/char_001_test/half.prefab', bundle.material('masked', half, mask), bundle.material('bare', half), half, mask)
        bundle.write(self.originals / OPERATOR)
        pc_layout.clear_game_cache()
        records, _, _ = worker.bundle_records(self.originals / OPERATOR)
        names = {record['pathId']: record for record in records}
        self.assertTrue(names[half]['alphaAmbiguous'])
        opaque, cover = drawing(PAGE, 8, alpha=False), drawing(PAGE, 8).getchannel('A').convert('RGBA')
        both = self.build([self.mod('both', {'a.png': (opaque, OPERATOR, names[half]['target']), 'b.png': (cover, OPERATOR, names[mask]['target'])})])
        self.assertEqual(both['skippedMods'], [])
        self.assertEqual(sorted(both['bundles'][0]['resources']), sorted([names[half]['target'], names[mask]['target']]))

    def test_a_patch_holds_only_its_bundles_and_gives_back_those_without_mods(self):
        mod = self.painting()
        patch = self.build([mod], patch=True, bundles=[OPERATOR, VOICE], output=str(self.runtime / 'PC-Bundles/reloads/a'))
        self.assertEqual([entry['logical'] for entry in patch['bundles']], [OPERATOR])
        self.assertEqual([entry['logical'] for entry in patch['removedBundles']], [VOICE])
        manifest = (self.runtime / 'PC-Bundles/reloads/a/manifest.tsv').read_text(encoding='utf-8').splitlines()
        self.assertEqual([line.split('\t')[0] for line in manifest], ['QAQR-ARKNIGHTS-PATCH', 'GAME', 'BUNDLE', 'REMOVE'])
        again = self.build([mod], patch=True, bundles=[OPERATOR], output=str(self.runtime / 'PC-Bundles/reloads/b'))
        self.assertEqual((again['reusedBundleCount'], again['variants']['taken']), (1, 1))

    def test_versions_are_prepared_ahead_as_patches(self):
        sets = [{'id': f'v{seed}', 'bundles': [OPERATOR], 'mods': [self.mod(f'm{seed}', {'a.png': (drawing(ART, seed), OPERATOR, 'illust_char_001_test_1.png')})]} for seed in (1, 2)]
        sets.append({'id': 'broken', 'bundles': [OPERATOR], 'mods': [{**sets[0]['mods'][0], 'folder': 'missing'}]})
        request = {**self.request([]), 'output': str(self.runtime / 'prepared'), 'sets': sets}
        result = bundle_builder.prepare(request)
        self.assertEqual([one['id'] for one in result['sets']], ['v1', 'v2'])
        self.assertTrue(all(Path(one['manifest']).is_file() for one in result['sets']))
        self.assertEqual([(one['id'], one['code']) for one in result['failed']], [('broken', 'inputChanged')])
        # The build that uses one of them finds it finished.
        self.assertEqual(self.build(sets[0]['mods'])['reusedBundleCount'], 1)

    def test_enlarged_pages_are_reported_then_taken_from_the_store_and_kept_in_the_bundle(self):
        mods = [self.painting(4), self.mod('chibi', {'front.png': (drawing(PAGE, 5), OPERATOR, 'front_char_001_test.png')})]
        plain = self.build(mods)
        rows = {row['role']: row for row in plain['missingTextures']}
        self.assertEqual({role: (row['mod'], row['toWidth']) for role, row in rows.items()}, {'illustration': ('art', 512), 'chibi': ('chibi', 256)})
        store = TextureStore(self.runtime)
        row = rows['illustration']
        with Image.open(row['source']['file']) as image:
            page = hd.hd_page(image.convert('RGBA'), 'illustration', digest=row['digests'][0], store=store, engine=engine.Lanczos())
        self.assertEqual(page.key, row['key'])
        ready = self.build(mods)
        self.assertEqual((ready['rebuildReasons'], [one['role'] for one in ready['missingTextures']]), ({'texturesReady': 1}, ['chibi']))
        texture = self.objects(ready)[self.ids['painting']].read()
        self.assertEqual((texture.m_Width, texture.m_MipCount, texture.m_TextureSettings.m_FilterMode), (512, 2, 2))
        self.assertAlmostEqual(self.objects(ready)[self.sprite].read_typetree()['m_RD']['downscaleMultiplier'], 2.0)
        # Without the store the page is read back from the bundle that has it.
        store.trim(0)
        changed = self.build([mods[0], self.mod('chibi', {'front.png': (drawing(PAGE, 6), OPERATOR, 'front_char_001_test.png')})])
        self.assertEqual(self.objects(changed)[self.ids['painting']].read().m_Width, 512)
        # Another choice of quality keeps the present page until its own is there.
        fast = self.build(mods, quality={'mode': 'fast'})
        self.assertEqual((self.objects(fast)[self.ids['painting']].read().m_Width, len(fast['missingTextures'])), (512, 2))
        off = self.build(mods, quality={'mode': 'off'})
        self.assertEqual((self.objects(off)[self.ids['painting']].read().m_Width, off['missingTextures']), (256, []))

    def test_enlarged_pages_have_room_for_every_level_the_game_reads(self):
        import enhance
        mods = [self.painting(4), self.mod('chibi', {'front.png': (drawing(PAGE, 5), OPERATOR, 'front_char_001_test.png')})]
        plain = self.build(mods)
        enhance.run({'runtime': str(self.runtime), 'gamePath': str(self.game), 'mode': 'quality', 'queue': plain['missingTextures']}, engine.Lanczos())

        def enlarged(result):
            found = [obj.read() for obj in self.objects(result).values() if obj.type.name == 'Texture2D']
            return [texture for texture in found if texture.m_MipCount > 1]
        ready = self.build(mods)
        # 512 x 512 in BC7 down to a single pixel, as Unity's CalculateImageMipMapSize has it.
        self.assertEqual(textures.chain_bytes(512, 512, 25), 349552)
        for texture in enlarged(ready):
            data = texture.get_image_data()
            self.assertEqual((len(data), texture.m_StreamData.size, texture.m_CompleteImageSize), (textures.chain_bytes(texture.m_Width, texture.m_Height, 25),) * 3)
            self.assertEqual(len(textures.stored(texture)), textures.chain_bytes(texture.m_Width, texture.m_Height, 25, 2))
        self.assertEqual(len(enlarged(ready)), 2)

        # Bundles of before are made again, with the pages they have. The others stay.
        voice = self.mod('voice', {'CN_001.wav': (audio.wav(bytes(8000), 32000, 1), VOICE)})
        self.build([*mods, voice])
        index = self.runtime / 'PC-Bundles/bundle-index.json'
        data = json.loads(index.read_text(encoding='utf-8'))
        for entry in data['bundles']:
            del entry['wholeChains']
        index.write_text(json.dumps(data), encoding='utf-8')
        TextureStore(self.runtime).trim(0)
        again = self.build([*mods, voice])
        self.assertEqual((again['rebuildReasons'], again['reusedBundleCount'], again['missingTextures'], len(enlarged(again))), ({'incompleteTextures': 1}, 1, [], 2))
        self.assertEqual(self.build([*mods, voice])['reusedBundleCount'], 2)

    def test_a_patch_with_enlarged_pages_is_made_once_while_the_library_still_has_the_plain_bundle(self):
        import enhance
        mod = self.painting()
        plain = self.build([mod])
        enhance.run({'runtime': str(self.runtime), 'gamePath': str(self.game), 'mode': 'quality', 'queue': plain['missingTextures']}, engine.Lanczos())
        patch = [self.build([mod], patch=True, bundles=[OPERATOR], output=str(self.runtime / name)) for name in ('a', 'b')]
        self.assertEqual([(one['reusedBundleCount'], one['variants']['taken'], one['missingTextures']) for one in patch], [(0, 0, []), (1, 1, [])])
        self.assertEqual(self.objects(patch[1], root=self.runtime / 'b')[self.ids['painting']].read().m_Width, 512)
        # The library takes the same bundle, and keeps it when the Mod leaves and returns.
        self.assertEqual(self.build([mod])['variants']['taken'], 1)
        self.build([])
        back = self.build([mod])
        self.assertEqual((back['reusedBundleCount'], self.objects(back)[self.ids['painting']].read().m_Width), (1, 512))

    @unittest.mock.patch.object(bundle_builder, 'bundle_assets', return_value={OPERATOR: (OPERATOR, [])})
    def test_own_art_is_enlarged_only_where_pages_are_ready(self, _):
        nothing = self.build([], originalHD=True)
        self.assertEqual((nothing['bundleCount'], sorted(row['role'] for row in nothing['missingTextures'])), (0, ['chibi', 'illustration']))
        row = next(row for row in nothing['missingTextures'] if row['role'] == 'illustration')
        self.assertEqual(row['source'], {'game': OPERATOR, 'pathId': str(self.ids['painting'])})
        hd.hd_page(self.art, 'illustration', digest=row['digests'][0], store=TextureStore(self.runtime), engine=engine.Lanczos())
        result = self.build([], originalHD=True)
        self.assertEqual((result['bundleCount'], self.objects(result)[self.ids['painting']].read().m_Width), (1, 512))

    @unittest.mock.patch.object(bundle_builder, 'bundle_assets', return_value={OPERATOR: (OPERATOR, [])})
    def test_what_a_build_misses_is_made_and_the_next_build_takes_it(self, _):
        import enhance
        import spine
        # A figure on a canvas of another shape, a colour with a mask of its own, and the game's own page.
        colour, cover = drawing(ART, 6, alpha=False), drawing(ART, 6).getchannel('A').convert('RGBA')
        mods = [self.mod('art', {'a.png': (colour, OPERATOR, 'illust_char_001_test_1.png'), 'b.png': (cover, OPERATOR, 'illust_char_001_test_1[alpha].png')})]
        plain = self.build(mods, originalHD=True)
        self.assertEqual(sorted((row['role'], 'game' in row['source']) for row in plain['missingTextures']), [('chibi', True), ('illustration', False)])
        request = {'runtime': str(self.runtime), 'gamePath': str(self.game), 'mode': 'quality', 'queue': plain['missingTextures']}
        self.assertEqual([len(enhance.run({**request, 'mode': 'fast'}, engine.Lanczos())[field]) for field in ('done', 'failed')], [0, 2])
        result = enhance.run(request, engine.Lanczos())
        self.assertEqual((sorted(result['done']), result['failed']), (sorted(row['key'] for row in plain['missingTextures']), []))
        with unittest.mock.patch.object(hd, 'enlarge', side_effect=AssertionError):
            self.assertEqual(len(enhance.run(request, engine.Lanczos())['done']), 2)
        ready = self.build(mods, originalHD=True)
        self.assertEqual((ready['missingTextures'], ready['rebuildReasons']), ([], {'texturesReady': 1}))
        sizes = {name: self.objects(ready)[path_id].read().m_Width for name, path_id in self.ids.items()}
        self.assertEqual(sizes, {'painting': 512, 'page': 256})
        # A device that is gone says nothing about the pages.
        with unittest.mock.patch.object(hd, 'enlarge', side_effect=engine.Unavailable('gone')), self.assertRaises(ValueError) as caught:
            enhance.run({**request, 'mode': 'fast', 'queue': [{**row, 'key': hd.key_of(row['role'], 'fast', (row['width'], row['height']), *row['digests'], split=row['split'])}
                                                               for row in plain['missingTextures']]}, engine.Lanczos())
        self.assertEqual(caught.exception.code, 'engineUnavailable')
        # A file that changed since fails alone.
        row = next(row for row in plain['missingTextures'] if 'file' in row['source'])
        drawing(ART, 40).save(row['source']['file'])
        TextureStore(self.runtime).trim(0)
        again = enhance.run(request, engine.Lanczos())
        self.assertEqual((len(again['done']), again['failed'][0]['code']), (1, 'inputChanged'))
        # Each page that fails says why, in a word the manager knows.
        other = enhance.run({**request, 'mode': 'fast'}, engine.Lanczos())
        self.assertEqual({row['code'] for row in other['failed']}, {'inputChanged'})
        TextureStore(self.runtime).trim(0)
        original = self.originals / OPERATOR
        self.list_originals()
        original.write_bytes(original.read_bytes()[:3000])
        row, = [row for row in enhance.run(request, engine.Lanczos())['failed'] if row['code'] != 'inputChanged']
        self.assertEqual((row['code'], row['bundle']), ('gameFileDamaged', OPERATOR))

    def test_a_loose_file_is_found_by_name_without_slowing_the_bound_ones(self):
        loose = self.mod('loose', {'front_char_001_test.png': (drawing(PAGE, 7), None)})
        self.assertEqual(self.build([loose])['bundles'][0]['resources'], ['front_char_001_test.png'])
        lost = self.build([self.painting(), self.mod('lost', {'front_char_999_none.png': (drawing(PAGE, 7), None)})])
        self.assertEqual((lost['bundleCount'], [one['mod'] for one in lost['skippedMods']]), (1, ['lost']))

    def test_path_ids_bind_an_object_whose_name_changed_in_the_file(self):
        mod = self.mod('id', {'x.png': (drawing(ART, 8), OPERATOR, 'renamed.png')})
        mod['resources'][0].update(pathId=str(self.ids['painting']), type='Texture2D', name='char_001_test_1')
        self.assertEqual(self.build([mod])['bundles'][0]['resources'], ['illust_char_001_test_1.png'])
        mod['resources'][0]['name'] = 'something else'
        self.assertEqual(len(self.build([mod])['skippedMods']), 1)

    def test_a_patch_follows_a_bundle_that_an_update_moved(self):
        former, asset = 'chararts/char_001_former.ab', 'dyn/arts/char_001_test/illust_char_001_test_1.prefab'
        mod = self.mod('art', {'illust.png': (drawing(ART, 9), former, 'illust_char_001_test_1.png'),
                               'leaf.png': (drawing((64, 64), 4), former, 'char_001_former__texture_leaf.png')})
        mod['assets'] = {former: [asset]}
        now = {OPERATOR: (OPERATOR, [asset, 'dyn/arts/other.prefab'])}
        with unittest.mock.patch.object(bundle_builder, 'bundle_assets', return_value=now), unittest.mock.patch.object(pc_layout, 'bundle_assets', return_value=now):
            patch = self.build([mod], patch=True, bundles=[former], output=str(self.runtime / 'a'))
            self.assertEqual([(entry['logical'], sorted(entry['assets'])) for entry in patch['bundles']], [(OPERATOR, [former, OPERATOR])])
            # Only what belonged to the former bundle goes by its name.
            self.assertEqual((patch['bundles'][0]['resources'], patch['adaptedMods']), (['illust_char_001_test_1.png'], [{'mod': 'art', 'left': ['leaf.png']}]))
            # Switched off, the Mod sends nothing but the names of its bundles.
            self.build([mod])
            off = self.build([], patch=True, bundles=[former], output=str(self.runtime / 'b'))
        self.assertEqual([entry['logical'] for entry in off['removedBundles']], [OPERATOR])

    def test_conflicts_need_the_users_approval(self):
        first, second = self.painting(1), self.mod('two', {'b.png': (drawing(ART, 2), OPERATOR, 'illust_char_001_test_1.png')})
        with self.assertRaisesRegex(ValueError, 'Conflicting') as caught:
            self.build([first, second], skipUnboundMods=False)
        self.assertEqual((caught.exception.code, caught.exception.mod), ('conflict', 'two'))
        kept = self.build([first, second])
        self.assertEqual((kept['bundles'][0]['inputs'], [row['mod'] for row in kept['skippedMods']]), (['art/illust.png'], ['two']))
        digest = bundle_builder.FileHashes().digest
        pair = [{'file': 'art/illust.png', 'sha256': digest(self.library / 'art/illust.png')}, {'file': 'two/b.png', 'sha256': digest(self.library / 'two/b.png')}]
        self.assertEqual(self.build([first, second], approvedPairs=[pair])['bundleCount'], 1)

    def test_a_voice_replaces_the_line_of_the_installed_language(self):
        samples = b''.join(int(9000 * (index % 50) / 50).to_bytes(2, 'little', signed=True) for index in range(16000))
        wave = audio.wav(samples, 32000, 1)
        mod = self.mod('voice', {'CN_002.wav': (wave, VOICE.replace('voice/', 'voice_cn/')), 'CN_009.wav': (wave, VOICE.replace('voice/', 'voice_cn/'))})
        result = self.build([mod])
        self.assertEqual((result['bundles'][0]['logical'], result['adaptedMods'], result['skippedMods']), (VOICE, [{'mod': 'voice', 'left': ['CN_009.wav']}], []))
        clips = {data.m_Name: data for obj in self.objects(result, VOICE).values() if obj.type.name == 'AudioClip' and (data := obj.read())}
        line = clips['CN_002']
        self.assertEqual((line.m_Frequency, line.m_Channels, line.m_Length, line.m_CompressionFormat), (32000, 1, 0.5, 0))
        self.assertEqual(audio.wav_from_fsb(worker.clip_data(line)), wave)
        self.assertEqual(worker.clip_data(clips['CN_003']), b'\x03' * 4000)

    def test_values_a_mod_changed_are_carried_over_and_nothing_else_is(self):
        import object_patch

        def bundle(platform, moved):
            result = Bundle(OPERATOR, platform)
            picture = result.texture('char_001_test_1', self.art)
            sprite = result.sprite('char_001_test_1', picture, ART, visible=(60, 60, 100, 120), ppu=50.0 if moved else 100.0)
            result.container('dyn/arts/char_001_test/illust_char_001_test_1.prefab', sprite, picture)
            place = result.add('Transform', {'m_LocalPosition': {'x': 3.5 if moved else 0.0}})
            owner = result.add('GameObject', {'m_Name': 'Spine', 'm_IsActive': not moved, 'm_Layer': 9 if moved else 0})
            # A script with a field that is seen and one of the battle.
            result.add('MonoBehaviour', {'m_Name': 'view', 'm_GameObject': fixture.pointer(owner), '_cameraSize': 9.0 if moved else 5.0, '_attackRange': 99.0 if moved else 1.0},
                       fields={'_cameraSize': 'float', '_attackRange': 'float'})
            return result, {'sprite': sprite, 'place': place, 'owner': owner, 'picture': picture}
        original, ids = bundle(fixture.WINDOWS, False)
        original.write(self.originals / OPERATOR)
        pc_layout.clear_game_cache()
        mod, base = UnityPy.load(bundle(fixture.ANDROID, True)[0].bytes()), UnityPy.load(original.bytes())
        document = object_patch.collect(mod, base)
        self.assertEqual({row['type']: row['set'] for row in document['objects']}, {
            'Sprite': {'m_PixelsToUnits': 50.0}, 'Transform': {'m_LocalPosition.x': 3.5}, 'GameObject': {'m_IsActive': False}, 'MonoBehaviour': {'_cameraSize': 9.0}})
        self.assertIsNone(object_patch.collect(base, UnityPy.load(original.bytes())))
        name = 'char_001_test.objects.json'
        row = self.mod('values', {name: (json.dumps(document).encode(), OPERATOR), 'a.png': (drawing(ART, 9), OPERATOR, 'illust_char_001_test_1.png')})
        objects = self.objects(self.build([row]))
        self.assertEqual(objects[ids['place']].read_typetree()['m_LocalPosition']['x'], 3.5)
        sprite = objects[ids['sprite']].read_typetree()
        # The sprite has the Mod's units and still shows the whole new picture.
        self.assertEqual((sprite['m_PixelsToUnits'], sprite['m_RD']['textureRect']['width'], sprite['m_RD']['uvTransform']['x']), (50.0, 256.0, 50.0))
        document['objects'].append({**document['objects'][0], 'type': 'MonoBehaviour', 'pathId': next(row['pathId'] for row in document['objects'] if row['type'] == 'MonoBehaviour'),
                                    'name': 'view', 'set': {'_attackRange': 99.0}})
        row = self.mod('values', {name: (json.dumps(document).encode(), OPERATOR)})
        self.assertIn('Unsupported object value', self.build([row])['skippedMods'][0]['error'])

    def test_a_json_skeleton_becomes_the_binary_one_the_game_reads(self):
        import spine
        model = json.dumps(MODEL).encode()
        result = self.build([self.mod('json', {'front.skel': (model, OPERATOR, 'front_char_001_test.skel')})])
        script = next(obj.read().m_Script for obj in self.objects(result).values() if obj.type.name == 'TextAsset' and obj.read().m_Name.endswith('.skel'))
        read = spine.read_skeleton(script.encode('utf-8', 'surrogateescape'))
        self.assertEqual((read['skeleton']['spine'], list(read['animations'])), ('3.8.99', ['Idle']))

    def test_a_bundle_whose_other_contents_suffered_is_never_published(self):
        import streams
        finish = streams.Streams.finish

        def careless(own):
            finish(own)
            for name in own.files:
                # The last content of the file is the texture `leaf`, which no Mod replaces.
                body = own.bundle.files[name].view
                body[len(body) - 20] ^= 1
        mod = self.mod('chibi', {'front.png': (drawing((64, 64), 5), OPERATOR, 'front_char_001_test.png')})
        with unittest.mock.patch.object(streams.Streams, 'finish', careless), self.assertRaisesRegex(ValueError, 'unrelated PC object lost'):
            self.build([mod])
        self.assertFalse((self.runtime / 'PC-Bundles/manifest.tsv').exists())

    def test_a_damaged_mod_is_left_out_of_builds_and_patches(self):
        whole = self.mod('whole', {'front.png': (drawing(PAGE, 5), OPERATOR, 'front_char_001_test.png')})
        damaged = [self.mod('picture', {'a.png': (b'\x89PNG\r\n\x1a\nno picture', OPERATOR, 'illust_char_001_test_1.png'), 'b.wav': (audio.wav(bytes(64), 8000, 1), VOICE, 'CN_001.wav')}),
                   self.mod('model', {'a.skel': (b'\x02h\x074.1.24' + bytes(40), OPERATOR, 'front_char_001_test.skel')}),
                   self.mod('atlas', {'a.atlas': (b'page.png\nregion\n', OPERATOR, 'front_char_001_test.atlas')}),
                   self.mod('sound', {'c.wav': (b'RIFF\0\0\0\0WAVE', VOICE, 'CN_002.wav')})]
        for fields in ({}, {'patch': True, 'bundles': [], 'output': str(self.runtime / 'patch')}):
            with self.subTest(fields=fields):
                result = self.build([whole, *damaged], **fields)
                rows = {row['mod']: row for row in result['skippedMods']}
                self.assertEqual({name: row['file'] for name, row in rows.items()}, {'picture': 'a.png', 'model': 'a.skel', 'atlas': 'a.atlas', 'sound': 'c.wav'})
                self.assertEqual({name: row['code'] for name, row in rows.items()}, {'picture': 'badPicture', 'model': 'skeletonVersion', 'atlas': 'badAtlas', 'sound': 'badSound'})
                self.assertTrue(all(row['error'] and ' at 0x' not in row['error'] for row in rows.values()))
                self.assertEqual([entry['inputs'] for entry in result['bundles']], [['whole/front.png']])
        with self.assertRaises(ValueError) as caught:
            self.build([whole, damaged[0]], skipUnboundMods=False)
        import errors
        self.assertEqual({field: errors.answer(caught.exception)[field] for field in ('code', 'mod', 'file')}, {'code': 'badPicture', 'mod': 'picture', 'file': 'a.png'})

    def test_a_file_made_to_break_the_reader_costs_only_its_own_mod(self):
        import struct
        import zlib

        def chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
        huge = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 20000, 20000, 8, 6, 0, 0, 0)) + chunk(b'IEND', b'')
        name = 'illust_char_001_test_1.png'
        bad = [self.mod('huge', {'a.png': (huge, OPERATOR, 'front_char_001_test.png')}),
               self.mod('deep', {'char_001_test.objects.json': (b'{"schemaVersion":1,"objects":' + b'[' * 100000, OPERATOR)})]
        for field, value in (('file', '../art/illust.png'), ('bundle', '../../x.ab'), ('target', '../x.png')):
            mod = self.mod('row ' + field, {'a.png': (drawing(ART, 2), OPERATOR, name)})
            mod['resources'][0][field] = value
            bad.append(mod)
        result = self.build([self.painting(1), *bad])
        self.assertEqual((result['bundles'][0]['inputs'], {row['mod']: row['code'] for row in result['skippedMods']}), (['art/illust.png'], {
            'huge': 'pictureTooLarge', 'deep': 'badValues', 'row file': 'badBinding', 'row bundle': 'badBinding', 'row target': 'badBinding'}))

    def test_every_mod_that_is_left_out_has_a_code(self):
        skeleton_cut, atlas = skeleton()[:-9], atlas_text('char_001_test', PAGE)
        atlas = atlas if isinstance(atlas, bytes) else atlas.encode()
        more = atlas.rstrip(b'\n') + b'\n\n' + atlas.lstrip(b'\n').replace(b'char_001_test.png', b'char_001_test2.png', 1)
        mods = [self.mod('whole', {'front.png': (drawing(PAGE, 5), OPERATOR, 'front_char_001_test.png')}),
                self.mod('cut', {'a.skel': (skeleton_cut, OPERATOR, 'front_char_001_test.skel')}),
                self.mod('pages', {'a.atlas': (more, OPERATOR, 'front_char_001_test.atlas')}),
                self.mod('values', {'char_001_test.objects.json': (json.dumps({'schemaVersion': 1, 'objects': [{'pathId': str(self.sprite), 'type': 'Sprite', 'name': 'char_001_test_1', 'set': {'m_Name': 'x'}}]}).encode(), OPERATOR)}),
                self.mod('unknown', {'a.exe': (b'MZ', OPERATOR, 'a.exe')}),
                self.mod('nowhere', {'a.png': (drawing(PAGE, 5), OPERATOR, 'front_char_009_none.png')})]
        result = self.build(mods)
        self.assertEqual({row['mod']: row['code'] for row in result['skippedMods']}, {
            'cut': 'badSkeleton', 'pages': 'missingPage', 'values': 'badValues', 'unknown': 'unknownFile', 'nowhere': 'unbound'})
        self.assertEqual([entry['inputs'] for entry in result['bundles']], [['whole/front.png']])

    def test_a_skeleton_is_read_to_the_end_once(self):
        import spine
        own = skeleton()
        model = self.mod('model', {'a.skel': (own, OPERATOR, 'front_char_001_test.skel')})
        with unittest.mock.patch.object(spine, 'check', wraps=spine.check) as read:
            self.build([model])
            # The bundle is made again for another picture, and by a process that starts anew.
            self.build([model, self.painting(1)])
            self.build([])
            self.build([model, self.painting(2)])
        self.assertEqual(read.call_count, 1)

    def test_a_damaged_original_costs_only_its_own_bundle(self):
        second = OPERATOR.replace('001', '002')
        self.operator(second).write(self.originals / second)
        file, name = self.originals / OPERATOR, 'illust_char_001_test_1.png'
        both = self.mod('both', {'a.png': (drawing(ART, 1), OPERATOR, name), 'b.png': (drawing(ART, 2), second, name)})
        other = self.mod('other', {'a.png': (drawing(PAGE, 3), second, 'front_char_001_test.png')})
        whole = file.read_bytes()
        self.list_originals()
        self.build([both, other])
        cut, overwritten = whole[:len(whole) // 2], whole[:50000] + bytes(4096) + whole[54096:]
        for damage, fields in ((cut, {}), (overwritten, {}), (b'', {}), (overwritten, {'dryRun': True}), (cut, {'patch': True, 'bundles': [OPERATOR, second], 'output': str(self.runtime / 'patch')})):
            with self.subTest(size=len(damage), fields=fields):
                file.write_bytes(damage)
                result = self.build([both, other], **fields)
                row, = result['skippedMods']
                self.assertEqual((row['mod'], row['code'], row['bundle']), ('both', 'gameFileDamaged', OPERATOR))
                self.assertTrue(row['error'])
                if not fields.get('dryRun'):
                    self.assertEqual([(entry['logical'], entry['inputs']) for entry in result['bundles']], [(second, ['both/b.png', 'other/a.png'])])
        # A running game gets its own file back.
        self.assertEqual([entry['logical'] for entry in result['removedBundles']], [OPERATOR])
        # Its own art is not enlarged, and that is no reason to stop either.
        with unittest.mock.patch.object(bundle_builder, 'bundle_assets', return_value={OPERATOR: (OPERATOR, [])}):
            self.assertEqual(self.build([other], originalHD=True)['bundleCount'], 1)
        with self.assertRaises(ValueError) as caught:
            self.build([both], skipUnboundMods=False)
        import errors
        answer = errors.answer(caught.exception)
        self.assertEqual((answer['code'], answer['bundle']), ('gameFileDamaged', OPERATOR))
        file.write_bytes(whole)
        self.assertEqual((self.build([both, other])['bundleCount'], self.build([both, other])['skippedMods']), (2, []))

    def test_an_original_that_fails_while_its_bundle_is_made_is_no_fault_of_the_mod(self):
        # Its names are known, and only then it turns out that an object cannot be read.
        import bundle_writer
        second = OPERATOR.replace('001', '002')
        self.operator(second).write(self.originals / second)
        pc_layout.clear_game_cache()
        name = 'illust_char_001_test_1.png'
        mod = self.mod('both', {'a.png': (drawing(ART, 1), OPERATOR, name), 'b.png': (drawing(ART, 2), second, name)})
        read = bundle_writer.Original.read

        def fails(own, obj):
            if own.relative == OPERATOR:
                obj = unittest.mock.Mock(read=unittest.mock.Mock(side_effect=KeyError('m_StreamData')))
            return read(own, obj)
        with unittest.mock.patch.object(bundle_writer.Original, 'read', fails):
            result = self.build([mod])
        self.assertEqual([entry['logical'] for entry in result['bundles']], [second])
        row, = result['skippedMods']
        self.assertEqual((row['code'], row['bundle'], row['error']), ('gameFileDamaged', OPERATOR, "KeyError: 'm_StreamData'"))

    def test_when_one_page_is_ready_the_others_are_not_made_again(self):
        import bundle_writer
        import enhance
        opaque, cover = drawing(PAGE, 8, alpha=False), drawing(PAGE, 8).getchannel('A').convert('RGBA')
        mods = [self.painting(4, (510, 510)), self.mod('chibi', {'a.png': (opaque, OPERATOR, 'front_char_001_test.png'), 'b.png': (cover, OPERATOR, 'front_char_001_test[alpha].png')}),
                self.mod('effect', {'c.png': (drawing((64, 64), 6), OPERATOR, 'char_001_test__texture_leaf.png')})]
        plain = self.build(mods)
        row = next(row for row in plain['missingTextures'] if row['role'] == 'chibi')
        enhance.run({'runtime': str(self.runtime), 'gamePath': str(self.game), 'mode': 'quality', 'queue': [row]}, engine.Lanczos())
        # Neither opened nor compressed: what stays comes out of the bundle that has it.
        with unittest.mock.patch.object(bundle_writer, 'load_picture', side_effect=AssertionError), unittest.mock.patch.object(textures, 'compress', side_effect=AssertionError):
            ready = self.build(mods)
        self.assertEqual((ready['rebuildReasons'], ready['buildStats']['enhancedTextures'], [one['role'] for one in ready['missingTextures']]), ({'texturesReady': 1}, 1, ['illustration']))
        # It is the bundle a build from nothing gives.
        import shutil
        for folder in ('PC-Bundles', 'Variants'):
            shutil.rmtree(self.runtime / folder, ignore_errors=True)
        self.assertEqual(self.build(mods)['bundles'][0]['replacementSha256'], ready['bundles'][0]['replacementSha256'])

    def test_a_sprite_that_starts_inside_its_texture_shows_the_picture_and_not_its_margin(self):
        for size, multiplier, start in (((260, 260), 1, 1), ((520, 520), 2, 1), ((256, 256), 1, 0), ((512, 512), 2, 0), ((700, 700), 700 / 256, 0)):
            with self.subTest(size=size):
                bundle = Bundle(OPERATOR)
                painting = bundle.texture('char_001_test_1', drawing((260, 260), 1))
                sprite = bundle.sprite('char_001_test_1', painting, (256, 256), visible=(60, 60, 100, 120), place=(1, 1))
                bundle.container('dyn/arts/char_001_test/illust_char_001_test_1.prefab', sprite, painting)
                bundle.write(self.originals / OPERATOR)
                pc_layout.clear_game_cache()
                objects = self.objects(self.build([self.painting(3, size)]))
                tree, width = objects[sprite].read_typetree(), objects[painting].read().m_Width
                render = tree['m_RD']
                self.assertAlmostEqual(render['downscaleMultiplier'], multiplier, places=5)
                self.assertEqual((render['textureRect']['x'], render['textureRect']['width'], tree['m_Rect']['x']), (start, 256, 1))
                # In pixels of the new texture: where a UI picture and where the mesh begins and ends.
                ends = [(start + side) * render['downscaleMultiplier'] for side in (0, 256)]
                unit, offset = render['uvTransform']['x'], render['uvTransform']['y']
                for value, end in zip((-1.28, 1.28), ends):
                    self.assertAlmostEqual((value * unit + offset) * render['downscaleMultiplier'], end, places=3)
                self.assertAlmostEqual(ends[1], size[0] - (3 * multiplier if start else 0), places=3)
                self.assertLessEqual(ends[1], width)

    def test_a_bundle_named_in_another_spelling_or_with_its_content_tag_stays_in_the_build(self):
        second, third = (OPERATOR.replace('001', number) for number in ('002', '003'))
        for name in (second, third):
            self.operator(name).write(self.originals / name)
        pc_layout.clear_game_cache()
        mods = [self.mod(name, {'a.png': (drawing(ART, 1), bundle, 'illust_char_001_test_1.png')}) for name, bundle in (
            ('one', OPERATOR), ('two', second.replace('chararts', 'CharArts')), ('three', third.replace('.ab', '.0a1b2c.ab')))]
        for _ in range(2):
            result = self.build(mods)
            self.assertEqual((result['bundleCount'], result['skippedMods']), (3, []))
            self.assertTrue(all((self.runtime / 'PC-Bundles' / entry['replacement']).is_file() for entry in result['bundles']))
        self.assertEqual(result['reusedBundleCount'], 3)

    def test_a_sprite_with_padding_or_a_rounded_rectangle_shows_just_its_picture(self):
        for rectangle, size, multiplier in (((253, 254), ART, 1.0), ((253, 254), (253, 254), 1.0), ((256.00012, 256.00012), ART, 1.0), ((253, 254), (506, 508), 2.0)):
            with self.subTest(rectangle=rectangle, size=size):
                bundle = Bundle(OPERATOR)
                painting = bundle.texture('char_001_test_1', self.art)
                sprite = bundle.sprite('char_001_test_1', painting, rectangle, visible=(60, 60, 100, 120))
                bundle.container('dyn/arts/char_001_test/illust_char_001_test_1.prefab', sprite, painting)
                bundle.write(self.originals / OPERATOR)
                pc_layout.clear_game_cache()
                result = self.build([self.painting(3, size)])
                render = self.objects(result)[sprite].read_typetree()['m_RD']
                self.assertAlmostEqual(render['downscaleMultiplier'], multiplier, places=5)
                self.assertAlmostEqual(render['textureRect']['width'], rectangle[0], places=3)
                # Such a picture may be enlarged.
                self.assertEqual([row['role'] for row in result['missingTextures']], ['illustration'])

    def test_an_earlier_bundle_gives_its_pages_only_while_it_is_that_bundle(self):
        import hashlib
        from bundle_writer import Pages
        self.build([self.painting(1)])
        file = self.runtime / 'PC-Bundles/bundles' / OPERATOR
        row = {'have': 'x' * 64, 'input': 'y' * 64, 'pathIds': [str(self.ids['painting'])]}
        for digest, there in ((hashlib.sha256(file.read_bytes()).hexdigest(), True), ('0' * 64, False)):
            pages = Pages({'mode': 'quality', 'rule': True, 'relative': OPERATOR, 'donors': [([str(file) + '.gone', str(file)], digest, [row], [])]})
            self.assertEqual(pages._donor('x' * 64, 'have')[0] is not None, there)

    def test_values_of_two_mods_for_one_object_meet(self):
        def values(**fields):
            return json.dumps({'schemaVersion': 1, 'objects': [{'pathId': str(self.sprite), 'type': 'Sprite', 'name': 'char_001_test_1', 'set': fields}]}).encode()
        mods = [self.mod(name, {name + '.objects.json': (content, OPERATOR)}) for name, content in (('a', values(m_PixelsToUnits=50.0)), ('b', values(**{'m_Pivot.x': 0.25})))]
        tree = self.objects(self.build(mods))[self.sprite].read_typetree()
        self.assertEqual((tree['m_PixelsToUnits'], tree['m_Pivot']['x']), (50.0, 0.25))

    def test_nothing_is_prepared_or_built_over_the_library(self):
        mod = self.painting()
        for output in (self.library, self.library.parent):
            with self.assertRaisesRegex(ValueError, 'outside'):
                self.build([mod], output=str(output))
            with self.assertRaisesRegex(ValueError, 'outside'):
                bundle_builder.prepare({**self.request([]), 'output': str(output), 'sets': [{'id': 'art', 'bundles': [OPERATOR], 'mods': [mod]}]})
        self.assertTrue((self.library / 'art/illust.png').is_file())

    def test_the_processes_of_a_build_end_with_the_worker(self):
        import ctypes
        import subprocess
        code = ('import sys; sys.path[:0] = %r\n'
                'import os, time, bundle_builder\n'
                'from concurrent.futures import ProcessPoolExecutor\n'
                'if __name__ == "__main__":\n'
                '    pool = ProcessPoolExecutor(1, initializer=bundle_builder._child_started)\n'
                '    print(pool.submit(os.getpid).result(), flush=True); time.sleep(60)\n') % sys.path[:4]
        script = self.runtime / 'parent.py'
        script.write_text(code, encoding='utf-8')
        with subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE) as parent:
            child = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(parent.stdout.readline()))
            parent.kill()
        self.addCleanup(ctypes.windll.kernel32.CloseHandle, child)
        self.assertEqual(ctypes.windll.kernel32.WaitForSingleObject(child, 10000), 0)

    def test_hashes_of_two_processes_are_kept_together(self):
        mods = [self.painting(1)]
        early = bundle_builder.Memory()
        early.hashes(str(self.runtime / 'file-hashes.tsv'))
        self.build(mods)
        # Another process that began before this build saves after it.
        own = early.held['hashes', str(self.runtime / 'file-hashes.tsv')]
        own.digest(self.game)
        own.save(only_used=False)
        self.assertEqual(self.build(mods)['filesRead'], 0)
        # What a plan reads, a launch need not read again.
        (self.runtime / 'file-hashes.tsv').unlink()
        self.build(mods, dryRun=True)
        self.assertEqual(self.build(mods, dryRun=True)['filesRead'], 0)

    def test_a_process_that_stays_reads_the_library_once(self):
        mod = self.painting()
        self.build([mod])
        self.addCleanup(setattr, bundle_builder, '_MEMORY', None)
        first = bundle_builder.serve(self.request([mod], patch=True, bundles=[OPERATOR], output=str(self.runtime / 'one')))
        with unittest.mock.patch.object(bundle_builder, 'read_index', side_effect=AssertionError), unittest.mock.patch.object(bundle_builder, 'FileHashes', side_effect=AssertionError):
            second = bundle_builder.serve(self.request([mod], patch=True, bundles=[OPERATOR], output=str(self.runtime / 'two')))
        self.assertEqual((first['reusedBundleCount'], second['reusedBundleCount'], second['filesRead']), (1, 1, 0))
        self.assertTrue(bundle_builder.serve(self.request([mod], dryRun=True))['dryRun'])
        with self.assertRaises(ValueError):
            bundle_builder.serve(self.request([mod]))

    def test_a_file_that_changes_during_the_build_stops_it(self):
        mod = self.painting()
        build = bundle_builder.Build.write

        def changed(own, *arguments):
            drawing(ART, 77).save(self.library / 'art/illust.png')
            return build(own, *arguments)
        with unittest.mock.patch.object(bundle_builder.Build, 'write', changed), self.assertRaises(ValueError) as caught:
            self.build([mod])
        self.assertEqual(caught.exception.code, 'inputChanged')


if __name__ == '__main__':
    import unittest.mock
    unittest.main()
