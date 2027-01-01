"""The index of finished pages: it alone says what there is, and mends itself."""
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import unity_fixture  # noqa: F401  The tools' folders.

import texture_store
from texture_store import TextureStore
from textures import Blocks


def key(number):
    return f'{number:064x}'


class IndexTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runtime = Path(folder.name)
        self.store = TextureStore(self.runtime)

    def put(self, *numbers, store=None):
        for number in numbers:
            (store or self.store).put(key(number), [Blocks(4, 4, 1, os.urandom(16), (4, 4), 25)])

    def fresh(self):
        """The store as another process sees it."""
        texture_store._INDEXES.clear()
        return TextureStore(self.runtime)

    def test_questions_are_answered_without_going_through_the_files(self):
        self.put(1, 2, 3)
        with unittest.mock.patch.object(texture_store.os, 'scandir', side_effect=AssertionError('a folder was listed')), \
                unittest.mock.patch.object(texture_store.os, 'listdir', side_effect=AssertionError('a folder was listed')):
            store = self.fresh()
            self.assertEqual(store.keys(), {key(1), key(2), key(3)})
            self.assertEqual(store.size(), sum(store.file(key(number)).stat().st_size for number in (1, 2, 3)))

    def test_a_store_without_an_index_gets_one(self):
        self.put(1, 2)
        (self.store.root / 'index.tsv').unlink()
        store = self.fresh()
        self.assertEqual(store.keys(), {key(1), key(2)})
        self.assertTrue((store.root / 'index.tsv').is_file())

    def test_a_page_removed_by_hand_is_made_again_and_one_that_was_not_noted_is_found(self):
        self.put(1, 2)
        self.store.file(key(1)).unlink()
        self.assertIsNone(self.store.get(key(1)))
        self.assertEqual((self.store.keys(), self.store.has(key(1))), ({key(2)}, False))
        moved = self.store.file(key(2)).read_bytes()
        self.store.file(key(3)).parent.mkdir(exist_ok=True)
        self.store.file(key(3)).write_bytes(moved)  # Ended before it was noted.
        self.assertTrue(self.store.has(key(3)))
        self.assertEqual(self.fresh().keys(), {key(2), key(3)})

    def test_what_was_used_least_goes_first_and_before_it_what_a_bundle_holds(self):
        with unittest.mock.patch.object(texture_store.time, 'time', side_effect=iter(range(1, 50))):
            self.put(1, 2, 3, 4)
            self.store.used([key(1)])
        size = self.store.size() // 4
        self.store.trim(3 * size + 2, held={key(3)})
        self.assertEqual(self.store.keys(), {key(1), key(2), key(4)})
        self.store.trim(2 * size + 2)
        self.assertEqual(self.store.keys(), {key(1), key(4)})
        self.assertFalse(self.store.file(key(2)).exists())

    def test_a_line_that_was_cut_costs_nothing_else(self):
        self.put(1)
        with open(self.store.root / 'index.tsv', 'ab') as stream:
            stream.write(b'+\t' + key(9).encode()[:20])
        store = self.fresh()
        self.put(2, store=store)
        self.assertEqual(self.fresh().keys(), {key(1), key(2)})

    def test_the_index_does_not_grow_without_end(self):
        with unittest.mock.patch.object(texture_store.Index, 'SPARE', 4):
            self.put(1)
            for _ in range(40):
                self.store.used([key(1)])
        self.assertLess(len((self.store.root / 'index.tsv').read_bytes().splitlines()), 10)
        self.assertEqual(self.fresh().keys(), {key(1)})

    def test_an_emptied_store_is_empty(self):
        self.put(1)
        import shutil
        shutil.rmtree(self.store.root)
        self.assertEqual((self.store.keys(), self.store.size()), (set(), 0))
        self.put(2)
        self.assertEqual(self.store.keys(), {key(2)})

    def test_processes_add_to_it_together(self):
        code = ('import sys; sys.path[:0] = sys.argv[3:]; import texture_store; from textures import Blocks\n'
                'store = texture_store.TextureStore(sys.argv[1])\n'
                'for number in range(60): store.put(f"{int(sys.argv[2]) + number:064x}", [Blocks(4, 4, 1, bytes(16), (4, 4), 25)])')
        paths = [path for path in sys.path if path]
        running = [subprocess.Popen([sys.executable, '-c', code, str(self.runtime), str(start), *paths]) for start in (0, 1000, 2000)]
        self.put(*range(5000, 5060))
        self.assertEqual([process.wait(60) for process in running], [0, 0, 0])
        self.assertEqual(len(self.store.keys()), 240)
        self.assertEqual(self.store.keys(), self.fresh().keys())


if __name__ == '__main__':
    unittest.main()
