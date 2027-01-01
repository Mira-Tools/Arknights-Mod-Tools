"""The resident worker: one JSON line per request on stdin, one per answer on stdout, in order,
until stdin closes. Starting the program costs more than most requests take.

Every action of worker.py is answered. The manager runs one process for the previews on screen
and another for work that may take longer: conversions, reviews, patches, exports. They share
nothing but the disk, so a review never holds up a picture.
"""
import contextlib
import gc
import json
import os
import sys
from pathlib import Path

from pc_layout import game_roots

# The files that say which bundles the game uses now.
GAME_LISTS = ('hot_update_list.json', 'persistent_res_list.json')


def reset_game_caches(listings):
    """A resident worker may outlive a game update or a change of game directory."""
    import gamedata
    import pc_layout
    import preview
    for contents in listings.values():
        contents.makers.clear()
    listings.clear()
    pc_layout.clear_game_cache()
    gamedata.clear_game_cache()
    preview.theme_art.cache_clear()


def game_stamp(request):
    """What the caches of the game depend on: the version the manager names, and the lists on disk,
    which the running game may replace at any time."""
    path = request.get('gamePath')
    stamps = []
    for folder in ('PersistentData/Bundles', 'StreamingAssets/AB/Windows') if path else ():
        for name in GAME_LISTS:
            try:
                stat = os.stat(Path(path).parent / 'Arknights_Data' / folder / name)
                stamps.append((stat.st_size, stat.st_mtime_ns))
            except OSError:
                stamps.append(None)
    return path, request.get('gameVersion'), tuple(stamps)


class Resident:
    def __init__(self, run, loading=None):
        """run answers a request without state. loading: a future that ends when UnityPy is ready."""
        self.run, self.loading, self.listings, self.game = run, loading, {}, None

    def answer(self, request):
        action = request.get('action')
        # The parts of an operator are in the game's manifest alone. That request, and warming up for
        # it, need not wait for the bundle reader.
        if self.loading is not None and not (action == 'operator-parts' or action == 'preview-warm' and request.get('originals')):
            self.loading.result()
            self.loading = None
        if 'gameVersion' in request or request.get('gamePath'):
            current = game_stamp(request)
            if 'gameVersion' not in request and self.game:
                current = (current[0], self.game[1], current[2])
            if self.game is not None and current != self.game:
                reset_game_caches(self.listings)
            self.game = current
        if action == 'preview-warm':
            # Requests share one worker. Only warm the file listings here: unpacking the game's full
            # asset index and profession table blocks the first click even for Mods that never need them.
            game_roots(request.get('gamePath'))
            return {'success': True}
        if action in ('preview-index', 'preview-extract'):
            return self.preview(request)
        try:
            if action == 'prepare' or action == 'build-bundles' and (request.get('patch') is True or request.get('dryRun') is True):
                # These keep hashes and names of bundles in memory between requests.
                import bundle_builder
                return bundle_builder.serve(request)
            return self.run(request)
        finally:
            # The objects of a bundle refer to each other. Give the memory back before waiting.
            gc.collect()

    def preview(self, request):
        """A request may carry the manager's cacheKey of its source: the listing of that source is
        kept for the next requests (the few most recent), so writing an item does not read it again."""
        import preview
        # Disk results survive a Mod toggle. The readers in Contents capture absolute file paths, so
        # they cannot follow a rename.
        stamp = request.get('cacheKey')
        key = (stamp, request.get('source')) if stamp else None
        contents = self.listings.pop(key, None) if key else None
        if contents is None:
            if key and len(self.listings) >= 3:
                # The maker closures refer back to their Contents. Break that cycle before parsing
                # the next bundle.
                self.listings.pop(next(iter(self.listings))).makers.clear()
            contents = preview.Contents(request)
        contents.files.blocks = request.get('blocks') is True
        if key:
            self.listings[key] = contents
        return preview.index(request, contents) if request['action'] == 'preview-index' else preview.extract(request, contents)

    def lines(self, source, target, failure):
        for line in source:
            if not line.strip():
                continue
            message = {}
            try:
                message = json.loads(line.decode('utf-8'))
                with contextlib.redirect_stdout(sys.stderr):
                    result = self.answer(message['request'])
            except Exception as error:
                result = failure(error)
            target.write(json.dumps({'id': message.get('id'), 'result': result}, ensure_ascii=False).encode('utf-8') + b'\n')
            target.flush()
