"""Finished enlarged pages, kept by what they were made from.

`<Runtime>/Textures/<2 hex>/<key>.bct`: 'BCT1', the length of a JSON header, the header, the blocks
of its pictures as one LZ4 block. A file appears under its name complete, or not at all.

`<Runtime>/Textures/index.tsv` says what there is, so that nobody goes through the files for it: a
line `+ key size time` for a page that was stored or used, `- key` for one that is gone. Later lines
count. The manager reads it too. What is not in it, or is in it but not on the disk, is put right
when the page is wanted."""
import contextlib
import json
import msvcrt
import os
import struct
import threading
import time
from pathlib import Path

import lz4.block

from textures import Blocks

MAGIC = b'BCT1'
LIMIT = 8 << 30


def leftover(file, stat):
    """Removes what a process that was ended had begun to write. Another one may be writing now."""
    if file.endswith('.new') and time.time() - stat.st_mtime > 86400:
        try:
            os.unlink(file)
        except OSError:
            pass


class Index:
    """What index.tsv says. Several processes add to it; each reads only what the others added."""
    NAME, SPARE = 'index.tsv', 2000

    def __init__(self, root):
        self.root, self.file = root, root / self.NAME
        self.guard = threading.RLock()
        self._empty()

    def _empty(self):
        self.pages, self.total, self.lines, self.read, self.identity = {}, 0, 0, 0, None

    @contextlib.contextmanager
    def _alone(self):
        """No other process changes the file meanwhile."""
        with self.guard, open(self.root / 'index.lock', 'a+b') as lock:
            until = time.monotonic() + 10
            while True:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > until:
                        raise
                    time.sleep(0.005)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def _take(self, line):
        fields = line.split('\t')
        if fields[0] == '+' and len(fields) == 4 and fields[2].isdecimal() and fields[3].isdecimal():
            self.total += int(fields[2]) - self.pages.get(fields[1], (0, 0))[0]
            self.pages[fields[1]] = int(fields[2]), int(fields[3])
        elif fields[0] == '-' and len(fields) == 2:
            self.total -= self.pages.pop(fields[1], (0, 0))[0]
        self.lines += 1

    def _catch_up(self):
        """Reads what was added. False when there is no file."""
        try:
            with open(self.file, 'rb') as stream:
                stat = os.fstat(stream.fileno())
                if (stat.st_dev, stat.st_ino) != self.identity or stat.st_size < self.read:
                    self._empty()
                    self.identity = stat.st_dev, stat.st_ino
                if stat.st_size > self.read:
                    stream.seek(self.read)
                    added = stream.read()
                    whole = added.rfind(b'\n') + 1
                    self.read += whole
                    for line in added[:whole].decode('ascii', 'replace').splitlines():
                        self._take(line)
                return True
        except OSError:
            self._empty()
            return False

    def _replace(self):
        temporary = self.root / f'index.{os.getpid()}.new'
        temporary.write_bytes(''.join(f'+\t{key}\t{size}\t{used}\n' for key, (size, used) in self.pages.items()).encode())
        os.replace(temporary, self.file)
        self._catch_up()

    def _found(self):
        """Goes through the files once, for a store that has no index."""
        self._empty()
        for folder in os.scandir(self.root):
            if folder.is_dir(follow_symlinks=False):
                for entry in os.scandir(folder.path):
                    stat = entry.stat()
                    if entry.name.endswith('.bct') and len(entry.name) == 68:
                        self.pages[entry.name[:-4]] = stat.st_size, stat.st_mtime_ns // 1_000_000
                    else:
                        leftover(entry.path, stat)
        self._replace()

    def current(self):
        """Key -> (size, time of the last use in milliseconds)."""
        with self.guard:
            if not self._catch_up() and self.root.is_dir():
                with self._alone():
                    if not self._catch_up():
                        self._found()
            return self.pages

    def add(self, sizes=(), gone=()):
        """Notes pages that were stored or used, with their sizes, and those that are gone."""
        now = int(time.time() * 1000)
        text = ''.join([*(f'+\t{key}\t{size}\t{now}\n' for key, size in sizes), *(f'-\t{key}\n' for key in gone)])
        if not text or not self.root.is_dir():
            return
        self.current()
        with self._alone():
            with open(self.file, 'ab') as stream:
                # What a process that was ended left of a line must not spoil this one.
                if stream.tell() > 0 and self._is_cut():
                    stream.write(b'\n')
                stream.write(text.encode())
            self._catch_up()
            if self.lines > 2 * len(self.pages) + self.SPARE:
                self._replace()

    def _is_cut(self):
        with open(self.file, 'rb') as stream:
            stream.seek(-1, os.SEEK_END)
            return stream.read(1) != b'\n'


_INDEXES = {}


class TextureStore:
    def __init__(self, runtime):
        self.root = Path(runtime) / 'Textures' if runtime else None

    @property
    def index(self):
        name = os.path.normcase(self.root)
        if name not in _INDEXES:
            _INDEXES[name] = Index(self.root)
        return _INDEXES[name]

    def file(self, key):
        return self.root / key[:2] / (key + '.bct')

    def keys(self):
        """The keys there are, as the index says."""
        return set(self.index.current()) if self.root else set()

    def size(self):
        self.index.current()
        return self.index.total

    def has(self, key):
        """Whether a page is there. Looks for its file: the work is saved only if it is."""
        if self.root is None:
            return False
        try:
            size = os.stat(self.file(key)).st_size
        except OSError:
            return False
        if key not in self.index.current():
            self.index.add([(key, size)])
        return True

    def used(self, keys):
        """Puts off the removal of pages that went into a bundle."""
        if self.root:
            pages = self.index.current()
            with contextlib.suppress(OSError):  # Only the order of removal depends on it.
                self.index.add([(key, pages[key][0]) for key in keys if key in pages])

    def get(self, key):
        """The pictures of a key, or None. A damaged file counts as missing and goes."""
        if self.root is None:
            return None
        file = self.file(key)
        try:
            raw = file.read_bytes()
        except FileNotFoundError:
            # Removed by hand. Otherwise the page would count as finished and be waited for.
            if key in self.index.current():
                self.index.add(gone=[key])
            return None
        except OSError:
            return None
        try:
            if raw[:4] != MAGIC:
                raise ValueError('Not a texture')
            length, = struct.unpack_from('<I', raw, 4)
            header = json.loads(raw[8:8 + length])
            data = lz4.block.decompress(memoryview(raw)[8 + length:], uncompressed_size=sum(item['bytes'] for item in header['pictures']))
            pictures, at = [], 0
            for item in header['pictures']:
                pictures.append(Blocks(item['width'], item['height'], item['mips'], data[at:at + item['bytes']], tuple(item['picture']), item['format']))
                at += item['bytes']
        except (ValueError, KeyError, TypeError, struct.error, lz4.block.LZ4BlockError):
            file.unlink(missing_ok=True)
            self.index.add(gone=[key])
            return None
        return pictures

    def put(self, key, pictures):
        header = json.dumps({'pictures': [{'width': item.width, 'height': item.height, 'mips': item.mips, 'format': item.format,
                                           'picture': list(item.picture), 'bytes': len(item.data)} for item in pictures]}).encode()
        file = self.file(key)
        file.parent.mkdir(parents=True, exist_ok=True)
        unfinished = self.root / 'unfinished'
        unfinished.mkdir(exist_ok=True)
        temporary = unfinished / f'{key}.{os.getpid()}.new'
        data = MAGIC + struct.pack('<I', len(header)) + header + lz4.block.compress(b''.join(item.data for item in pictures), store_size=False)
        temporary.write_bytes(data)
        os.replace(temporary, file)
        self.index.add([(key, len(data))])

    def trim(self, limit=LIMIT, held=()):
        """Removes the pages used least beyond the limit, first those a bundle of the library holds."""
        if self.root is None or not self.root.is_dir():
            return
        with contextlib.suppress(OSError):
            for entry in os.scandir(self.root / 'unfinished'):
                leftover(entry.path, entry.stat())
        pages, total, gone = self.index.current(), self.index.total, []
        if total <= limit:
            return
        for key in sorted(pages, key=lambda key: (key not in held, pages[key][1])):
            if total <= limit:
                break
            try:
                self.file(key).unlink(missing_ok=True)
            except OSError:
                continue  # Read at this moment.
            total -= pages[key][0]
            gone.append(key)
        self.index.add(gone=gone)
