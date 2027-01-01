"""Makes the enlarged pages a build reported as missing, in the order they are asked for.

Reading, enlarging and compressing overlap: the graphics device is what everything else waits for.
Finished pages are in the store at once, so ending the process loses at most the ones under way."""
import hashlib
import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import engine as engines
import hd
import textures
from bundle_builder import report, runtime_of
from bundle_writer import contents, load_picture, on_frame, script_bytes
from errors import DAMAGE, Failure, answer, reading
from texture_store import LIMIT, TextureStore

AHEAD = 3


class Originals:
    """Pages of the game's own bundles. The rows of a bundle come together, so the last few stay open."""
    def __init__(self, game_path):
        self.game_path, self.open = game_path, {}

    def object(self, bundle, path_id, digest=None):
        import UnityPy
        import worker  # Registers the game's compression.
        from names_index import healthy
        from pc_layout import game_roots, listed_md5, requested_bundles
        if bundle not in self.open:
            roots = game_roots(self.game_path)
            files = requested_bundles(roots, [bundle])
            if len(files) != 1:
                raise Failure('gameChanged', 'The game no longer has the bundle ' + bundle)
            while len(self.open) > 3:
                self.open.pop(next(iter(self.open)))
            with reading(bundle):
                env = UnityPy.load(healthy(files[0][1], listed_md5(roots, *files[0])))
                self.open[bundle] = {str(obj.path_id): obj for obj in env.objects}
        obj = self.open[bundle].get(str(path_id))
        if obj is None:
            raise Failure('gameChanged', 'The game no longer has this texture')
        with reading(bundle):
            data = obj.read()
            if digest and hashlib.sha256(textures.stored(data)).hexdigest() != digest:
                raise Failure('gameChanged', 'The game has another texture now')
            return data


def _atlas(place, originals):
    if 'file' in place:
        try:
            return Path(place['file']).read_bytes().decode('utf-8-sig', 'replace')
        except OSError as error:
            raise Failure('inputChanged', 'The atlas of the page cannot be read any more') from error
    return script_bytes(originals.object(place['game'], place['pathId'])).decode('utf-8-sig', 'replace')


def load(row, originals):
    """(picture with its coverage, areas of the page). The sources must be what the key was made from."""
    from worker import texture_picture
    source, (digest, mask_digest, areas) = row['source'], row['digests']
    split, mask = row['split'], None
    if 'game' in source:
        image = texture_picture(originals.object(source['game'], source['pathId'], digest)).convert('RGBA')
        if source.get('maskId'):
            mask = texture_picture(originals.object(source['game'], source['maskId'], mask_digest)).convert('RGBA')
    else:
        image = load_picture(source['file'], digest.partition('@')[0])
        if source.get('mask'):
            mask = load_picture(source['mask'], mask_digest)
        if source.get('frame'):
            image = on_frame(image, source['frame'])
    if mask is not None:
        image = hd.with_mask(image, mask)
    regions = hd.regions_of(_atlas(source['atlas'], originals), source.get('page', 0)) if source.get('atlas') and areas else ()
    if hd.digest_of(regions) != areas or list(image.size) != [row['width'], row['height']]:
        raise Failure('inputChanged', 'The page changed since it was planned')
    return image, regions


def run(request, engine=None):
    runtime = runtime_of(request)
    if runtime is None:
        raise ValueError('The data folder is needed to keep enlarged pages')
    mode, store, queue = request['mode'], TextureStore(runtime), request['queue']
    if mode not in engines.MODELS or not isinstance(queue, list):
        raise ValueError('Invalid enhancement request')
    done, failed, total = [], [], len(queue)
    waiting = []
    for row in queue:
        if row['key'] != hd.key_of(row['role'], mode, (row['width'], row['height']), *row['digests'], split=row['split']):
            failed.append({'key': row['key'], 'code': 'inputChanged', 'error': 'The page belongs to another choice of quality or version of the tools'})
        elif store.has(row['key']):
            done.append(row['key'])
        else:
            waiting.append(row)
    if not waiting:
        return {'success': True, 'done': done, 'failed': failed, 'engine': None}
    try:
        engine = engine or engines.shared(str(runtime))
    except engines.Unavailable as error:
        raise Failure('engineUnavailable', str(error)) from error
    originals = Originals(request.get('gamePath'))
    report('enhance', len(done), total)

    def finish(row, image, enlarged):
        store.put(row['key'], hd.finish(image, enlarged, row['split'], workers=2))

    def settle(row, action):
        try:
            action()
        except engines.Unavailable as error:
            # The device is gone. The other pages would fail as well, and there is nothing wrong with them.
            raise Failure('engineUnavailable', str(error)) from error
        except (*DAMAGE, RuntimeError) as error:
            failed.append({'key': row['key'], 'code': 'failed', **{field: value for field, value in answer(error).items() if field in ('error', 'errorType', 'code', 'file', 'bundle')}})
            return
        done.append(row['key'])
        try:
            sys.stderr.write(f"QAQR-ENHANCED\t{row['key']}\t{row['bundle']}\n")
            sys.stderr.flush()
        except (AttributeError, OSError, ValueError):
            pass
        report('enhance', len(done) + len(failed), total)
    # One reader keeps the originals of a bundle together; two writers keep up with the device.
    with ThreadPoolExecutor(1) as reader, ThreadPoolExecutor(2) as writer:
        rows, read, written = iter(waiting), deque(), deque()

        def more():
            for row in rows:
                read.append((row, reader.submit(load, row, originals)))
                return
        for _ in range(AHEAD):
            more()
        while read:
            row, loaded = read.popleft()
            more()

            def enlarge(row=row, loaded=loaded):
                image, regions = loaded.result()
                written.append((row, writer.submit(finish, row, image, hd.enlarge(image, mode, engine, regions))))
            try:
                enlarge()
            except (*DAMAGE, RuntimeError) as error:
                settle(row, lambda error=error: (_ for _ in ()).throw(error))
            while len(written) > AHEAD or (written and written[0][1].done()):
                row, result = written.popleft()
                settle(row, result.result)
        while written:
            row, result = written.popleft()
            settle(row, result.result)
    store.trim(int((request.get('limits') or {}).get('textures', LIMIT)))
    return {'success': True, 'done': done, 'failed': failed, 'engine': engine.id}
