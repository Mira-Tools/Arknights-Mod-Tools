"""Finished enlarged pages, kept by what they were made from.

`<Runtime>/Textures/<2 hex>/<key>.bct`: 'BCT1', the length of a JSON header, the header, the blocks
of its pictures as one LZ4 block. A file appears under its name complete, or not at all."""
import json
import os
import struct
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


class TextureStore:
    def __init__(self, runtime):
        self.root = Path(runtime) / 'Textures' if runtime else None

    def file(self, key):
        return self.root / key[:2] / (key + '.bct')

    def keys(self):
        """The keys there are. Looks at folders, not at files."""
        found = set()
        if self.root:
            try:
                folders = [entry.path for entry in os.scandir(self.root) if entry.is_dir(follow_symlinks=False)]
            except OSError:
                return found
            for folder in folders:
                found.update(name[:-4] for name in os.listdir(folder) if name.endswith('.bct') and len(name) == 68)
        return found

    def has(self, key):
        return self.root is not None and self.file(key).is_file()

    def get(self, key):
        """The pictures of a key, or None. A damaged file counts as missing and goes."""
        if self.root is None:
            return None
        file = self.file(key)
        try:
            raw = file.read_bytes()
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
            return None
        try:
            os.utime(file)
        except OSError:
            pass  # Only the order of removal depends on it.
        return pictures

    def put(self, key, pictures):
        header = json.dumps({'pictures': [{'width': item.width, 'height': item.height, 'mips': item.mips, 'format': item.format,
                                           'picture': list(item.picture), 'bytes': len(item.data)} for item in pictures]}).encode()
        file = self.file(key)
        file.parent.mkdir(parents=True, exist_ok=True)
        temporary = file.with_name(f'{key}.{os.getpid()}.new')
        temporary.write_bytes(MAGIC + struct.pack('<I', len(header)) + header + lz4.block.compress(b''.join(item.data for item in pictures), store_size=False))
        os.replace(temporary, file)

    def trim(self, limit=LIMIT, held=()):
        """Removes the pages used least beyond the limit, first those a bundle of the library holds."""
        if self.root is None or not self.root.is_dir():
            return
        files, total = [], 0
        for folder in os.scandir(self.root):
            if folder.is_dir(follow_symlinks=False):
                for entry in os.scandir(folder.path):
                    stat = entry.stat()
                    if not entry.name.endswith('.bct'):
                        leftover(entry.path, stat)
                        continue
                    total += stat.st_size
                    files.append((entry.name[:-4] not in held, stat.st_mtime_ns, stat.st_size, entry.path))
        for _, _, size, path in sorted(files):
            if total <= limit:
                return
            try:
                os.unlink(path)
                total -= size
            except OSError:
                pass
