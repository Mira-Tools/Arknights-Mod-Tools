"""Which enlarged page of the texture store belongs to a picture that is shown, without making it.

The rows are those a build notes for its missing pages, from the same code, so the page a preview
asks for is the page the game gets."""
import hashlib
import re
from pathlib import Path

from PIL import Image

import hd
import textures
from bundle_writer import Writer, identity, on_frame
from pc_layout import game_roots, logical_path, requested_bundles
from texture_pairs import normalized, read_rgba, use_mask
from texture_store import TextureStore

FIELDS = ('key', 'target', 'role', 'width', 'height', 'toWidth', 'toHeight', 'digests', 'split', 'source')


def digest(file):
    with Path(file).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


# The bundles asked about last: someone who looks at the versions of a part asks about one again and again.
_opened = {}


class Rows:
    def __init__(self, roots, mode):
        self.roots, self.mode, self.files = roots, mode, {}

    def writer(self, bundle):
        """The plan of one bundle of the game, with nothing replaced in it, and its file."""
        key = bundle.casefold()
        if key not in self.files:
            self.files[key] = next(iter(requested_bundles(self.roots, [bundle])), None)
        if self.files[key] is None:
            return None
        logical, file = self.files[key]
        stat = file.stat()
        state = str(file), stat.st_size, stat.st_mtime_ns
        writer = _opened.pop(state, None)
        if writer is None:
            writer = Writer({'mode': self.mode, 'rule': True, 'relative': logical, 'original': str(file), 'aliases': [], 'runtime': None})
        while len(_opened) >= 2:
            del _opened[next(iter(_opened))]
        _opened[state] = writer
        writer.pages.mode = self.mode
        return writer, file

    def row(self, page):
        bundle, source = logical_path(page['bundle']), page['source']
        found = self.writer(bundle) if self.mode != 'off' else None
        if found is None:
            return None
        writer, original = found
        writer.pages.rows, writer.atlases, writer.winners = [], {}, {}
        records = writer.original.records
        if 'pathId' in source and source.get('pathId') is not None and not source.get('file'):
            # An object of a Mod's own bundle becomes a page once the bundle is converted.
            if source.get('bundle') and Path(source['bundle']).resolve() != Path(original).resolve():
                return None
            record = next((record for record in records if str(record['pathId']) == str(source['pathId']) and not record.get('earlierName')), None)
            return self.own(writer, record) if record else None
        name = normalized(page['target'])
        record = next((record for record in records if normalized(record['target']) == name and record['kind'] == 'texture'), None)
        return self.replaced(writer, record, page) if record else None

    def noted(self, writer, record, role, size, objects, digests, source):
        writer.pages.find(record['target'], role, size, objects, digests, source)
        return next(({'bundle': writer.relative, **{field: row[field] for field in FIELDS}} for row in writer.pages.rows), None)

    def own(self, writer, record):
        obj, mask = record['object'], record.get('alphaObject')
        data = obj.read()
        size = data.m_Width, data.m_Height
        if hd.role_of(writer.relative, record['target']) is None or hd.target_size(size) is None:
            return None
        role, areas, atlas = writer.role(record, writer.covers(obj, size, size)[0])
        objects = [obj] if mask is None else [obj, mask]
        digests = [hashlib.sha256(textures.stored(one.read())).hexdigest() for one in objects]
        source = {'game': writer.relative, 'pathId': str(obj.path_id), **({'maskId': str(mask.path_id)} if mask is not None else {}), **atlas}
        return self.noted(writer, record, role, size, objects, (digests[0], digests[1] if mask is not None else None, areas), source)

    def replaced(self, writer, record, page):
        obj, mask, source = record['object'], record.get('alphaObject'), page['source']
        file, cover = source['file'], source.get('mask')
        with Image.open(file) as image:
            size = image.size
        data = obj.read()
        frame, _, margin = writer.covers(obj, (data.m_Width, data.m_Height), size)
        given, mask_digest = {'file': str(file)}, None
        if record.get('alphaAmbiguous'):
            mask = None
        elif cover and use_mask(read_rgba(file) if source.get('inferred') else None, bool(source.get('inferred'))):
            given, mask_digest = {**given, 'mask': str(cover)}, digest(cover)
        own = digest(file)
        if frame and mask is None and not margin:
            shaped = on_frame(Image.new('RGBA', size), frame).size
            if shaped != size:
                own, size = f'{own}@{round(frame[0])}x{round(frame[1])}', shaped
        if page.get('atlas'):
            stem = re.sub(r'__page\d+$', '', record['target'].rsplit('.', 1)[0])
            script = writer.original.by_target.get(stem + '.atlas')
            if script is not None:
                writer.winners = {identity(script['object']): {'file': str(page['atlas']), 'digest': digest(page['atlas'])}}
        role, areas, atlas = writer.role(record, frame)
        extra = {'frame': [round(side) for side in frame]} if '@' in own else {}
        return self.noted(writer, record, role, size, [obj] if mask is None else [obj, mask], (own, mask_digest, areas), {**given, **atlas, **extra})


def run(request):
    rows, store = Rows(game_roots(request.get('gamePath')), request.get('mode') or 'quality'), TextureStore(request.get('runtime'))
    result = []
    for page in request['pages']:
        try:
            row = rows.row(page)
        except Exception:
            row = None  # A page that cannot be read has no enlarged one.
        result.append({**row, 'available': store.has(row['key'])} if row else None)
    return {'success': True, 'rows': result}
