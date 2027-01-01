"""Finished bundles that no build uses now, so that switching back costs nothing.

`<Runtime>/Variants/<outputKey>.ab` with its index entry beside it. The key covers everything a
bundle is made from, so a file found under it is the bundle that would be built."""
import json
import os
import shutil
from pathlib import Path

from texture_store import leftover

LIMIT = 6 << 30


def link(file, target):
    """The same file under a second name, or a copy where the volume has no links."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    try:
        os.link(file, target)
    except OSError:
        shutil.copyfile(file, target)


def enlarged(entry):
    return sum(bool(page.get('have')) for page in entry.get('pages', []))


def readable(entry):
    """Whether the game can show the enlarged pages of a bundle. The first ones were stored without
    the room for the mip levels the game reads, see `textures.bytes_read`."""
    return bool(entry.get('wholeChains')) or not enlarged(entry)


class Variants:
    def __init__(self, runtime):
        self.root = Path(runtime) / 'Variants' if runtime else None

    def get(self, key):
        """(entry, file) of a kept bundle, or None. Whoever takes it checks its hash."""
        if self.root is None:
            return None
        file, note = self.root / (key + '.ab'), self.root / (key + '.json')
        try:
            entry = json.loads(note.read_text(encoding='utf-8'))
            if entry.get('outputKey') != key or not file.is_file():
                return None
            os.utime(note)
            return entry, file
        except (OSError, ValueError, AttributeError):
            return None

    def keep(self, entry, file, *, move):
        key = entry.get('outputKey')
        if self.root is None or not key:
            return False
        target, note = self.root / (key + '.ab'), self.root / (key + '.json')
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            # The same key with other contents: enlarged pages arrived meanwhile.
            present = self.get(key)
            if present and readable(present[0]) and enlarged(present[0]) > enlarged(entry):
                return False
            if not present or present[0].get('replacementSha256') != entry.get('replacementSha256'):
                temporary = self.root / f'{key}.{os.getpid()}.new'
                if move:
                    os.replace(file, temporary)
                else:
                    link(file, temporary)
                os.replace(temporary, target)
            note.write_text(json.dumps(entry, ensure_ascii=False), encoding='utf-8')
            return True
        except OSError:
            return False  # Without it the bundle is built again when it is wanted.

    def forget(self, key):
        for ending in ('.json', '.ab'):
            try:
                (self.root / (key + ending)).unlink(missing_ok=True)
            except OSError:
                pass

    def trim(self, limit=LIMIT):
        """Removes what was not used for longest beyond the limit."""
        if self.root is None or not self.root.is_dir():
            return
        kept, total, notes = [], 0, {}
        for entry in os.scandir(self.root):
            stat = entry.stat()
            if entry.name.endswith('.ab'):
                total += stat.st_size
                kept.append((entry.name[:-3], stat.st_size))
            elif entry.name.endswith('.json'):
                notes[entry.name[:-5]] = stat.st_mtime_ns
            else:
                leftover(entry.path, stat)
        for key, size in sorted(kept, key=lambda item: notes.get(item[0], 0)):
            if total <= limit:
                return
            self.forget(key)
            total -= size
