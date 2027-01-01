"""Edit packages of UABE and UABEA (.emip): the raw data of single objects, by bundle and path id.

Layout, little endian: b'EMIP', a flag for a class database, name, author and description, then per
file a flag for bundles, its path on the author's PC, and its replacers. A string has a 16 bit
length. Read from the public source of UABEA (UABEAvalonia/Logic/Emip.cs).
"""
import struct
from pathlib import PurePosixPath

import worker
from errors import Reason
from pc_layout import requested_bundles

MAX_PACKAGE = 512 * 1024 * 1024
REMOVE, REPLACE, FROM_ASSETS = 0, 2, 4


class Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def take(self, size):
        if size < 0 or self.at + size > len(self.data):
            raise ValueError('The edit package ends early')
        self.at += size
        return self.data[self.at - size:self.at]

    def number(self, form):
        value, = struct.unpack('<' + form, self.take(struct.calcsize('<' + form)))
        return value

    def text(self):
        return self.take(self.number('H')).decode('utf-8', 'replace')


def replacer(reader, objects):
    kind, holder = reader.number('h'), reader.number('B')
    if holder == 0:
        reader.text(), reader.text(), reader.number('B')
        count = reader.number('q')
        if kind != FROM_ASSETS or not 0 <= count <= 100000:
            raise ValueError('The edit package replaces whole files')
        for _ in range(count):
            replacer(reader, objects)
        return
    if holder != 1:
        raise ValueError('Unknown entry in the edit package')
    reader.number('B'), reader.number('i')
    path_id, class_id = reader.number('q'), reader.number('i')
    reader.number('H')
    reader.take(12 * reader.number('i'))
    if kind == REMOVE:
        return
    if kind != REPLACE or reader.number('B'):
        raise ValueError('Unknown entry in the edit package')
    for _ in range(2):  # hashes of the fields and of the script
        if reader.number('B'):
            reader.take(16)
    if reader.number('B'):
        raise ValueError('Edit packages with a class database are not supported')
    objects[path_id] = class_id, reader.take(reader.number('q'))


def read_package(data):
    """(path, {path id: (class, raw data)}) for each file it edits."""
    reader = Reader(data)
    if reader.take(4) != b'EMIP':
        raise ValueError('Not an edit package')
    if reader.number('B'):
        raise ValueError('Edit packages with a class database are not supported')
    for _ in range(3):
        reader.text()
    count = reader.number('i')
    if not 0 <= count <= 1000:
        raise ValueError('Invalid edit package')
    files = []
    for _ in range(count):
        reader.number('B')
        path, objects = reader.text(), {}
        for _ in range(reader.number('i')):
            replacer(reader, objects)
        files.append((path, objects))
    return files


def edited_bundles(file, roots):
    """The game's own bundles with the edits in them, as (logical path, bytes)."""
    if file.stat().st_size > MAX_PACKAGE:
        raise ValueError('The edit package is too large')
    for path, objects in read_package(file.read_bytes()):
        parts = [part for part in path.replace('\\', '/').split('/') if part not in ('', '.', '..') and ':' not in part]
        name = PurePosixPath(*parts).as_posix() if parts else ''
        found = requested_bundles(roots, [name if name.lower().endswith('.ab') else name + '.ab']) if name else []
        if len(found) != 1:
            raise Reason('unbound', f'The game has no bundle {PurePosixPath(name).name}')
        logical, original = found[0]
        env = worker.UnityPy.load(original.read_bytes())
        edited = 0
        for asset in env.assets:
            for path_id, (class_id, data) in objects.items():
                obj = asset.objects.get(path_id)
                if obj is not None and obj.class_id == class_id:
                    obj.set_raw_data(bytes(data))
                    edited += 1
        if objects and not edited:
            raise Reason('unbound', f'The game has none of the edited objects in {logical}')
        yield logical, next(iter(env.files.values())).save()
