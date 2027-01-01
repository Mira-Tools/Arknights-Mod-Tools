"""What each original bundle holds that a Mod can replace, remembered by its content.

Finding the place of a resource needs only the names, types and path ids in a bundle. They depend on
the bundle's bytes, its logical name and the bundles read as part of it. `<Runtime>/bundle-names.json`
keeps them outside the build folder, so neither a new build generation nor a dry run reads every
original again."""
import hashlib
import json
import os

# Raise it when bundle_records gives other names or hd other pages for the same bundle.
SCHEMA = 1


def healthy(file, md5):
    """The bytes of an original, when they are what the game lists. UnityPy reads a bundle that is cut
    off or overwritten without a word, and its other contents would go into the new bundle as they are."""
    with open(file, 'rb') as stream:
        data = stream.read()
    if md5 and hashlib.md5(data).hexdigest() != md5:
        raise ValueError(f'{len(data)} bytes that are not the ones the game lists')
    return data


def describe(task):
    """The names of one original, or why it cannot be read. Runs in a process of its own for many of them."""
    from pathlib import Path
    from errors import GameFileDamaged, reading
    from worker import bundle_records
    file, aliases, md5 = task
    try:
        with reading(file):
            records, _, platforms = bundle_records(Path(file), aliases=[(stem, frozenset(paths)) for stem, paths in aliases], data=healthy(file, md5))
            if not platforms:
                raise ValueError('There are no Unity objects in it')
    except GameFileDamaged as error:
        return {'damaged': error.reason}
    return [[record['target'], str(record['pathId']), record['type'], record['asset']] for record in records]


class NamesIndex:
    def __init__(self, file=None):
        self.file, self.known, self.used, self.changed = file, {}, {}, False
        if file:
            try:
                with open(file, encoding='utf-8') as stream:
                    data = json.load(stream)
                if data.get('schemaVersion') == SCHEMA and isinstance(data.get('bundles'), dict):
                    self.known = data['bundles']
            except (OSError, ValueError, AttributeError):
                pass  # Every original asked for is read once.

    @staticmethod
    def key(relative, content, aliases):
        views = [(stem, sorted(paths)) for stem, paths in aliases]
        return hashlib.sha256(json.dumps([relative.casefold(), content, views]).encode()).hexdigest()

    def get(self, wanted, run):
        """Names by bundle for {relative: (file, content hash, aliases, listed MD5)}. `run(function, tasks)` reads
        those not known, several at once. For an original that cannot be read: {'damaged': why}."""
        keys = {relative: self.key(relative, content, aliases) for relative, (_, content, aliases, _) in wanted.items()}
        unread, damaged = [relative for relative, key in keys.items() if key not in self.known], {}
        if unread:
            tasks = [(str(wanted[relative][0]), [(stem, sorted(paths)) for stem, paths in wanted[relative][2]], wanted[relative][3]) for relative in unread]
            for relative, names in zip(unread, run(describe, tasks)):
                if isinstance(names, dict):
                    damaged[relative] = names
                else:
                    self.known[keys[relative]] = names
                    self.changed = True
        found = {relative: self.known[key] for relative, key in keys.items() if relative not in damaged}
        self.used.update((keys[relative], names) for relative, names in found.items())
        return {**found, **damaged}

    # Skeletons that were read to the end once, by their content.
    def whole(self, digest):
        key = 'skeleton:' + digest
        if key in self.known:
            self.used[key] = True
        return key in self.known

    def note_whole(self, digests):
        for digest in digests:
            self.known['skeleton:' + digest] = self.used['skeleton:' + digest] = True
            self.changed = True

    def save(self, *, only_used):
        """A look at the whole library keeps what it met. The originals of older game versions go."""
        if not self.file or not (self.changed or (only_used and len(self.used) != len(self.known))):
            return
        temporary = f'{self.file}.{os.getpid()}.new'
        try:
            with open(temporary, 'w', encoding='utf-8') as stream:
                json.dump({'schemaVersion': SCHEMA, 'bundles': self.used if only_used else self.known}, stream, ensure_ascii=False, separators=(',', ':'))
            os.replace(temporary, self.file)
            self.changed = False
        except OSError:
            pass  # Not kept: the next build reads those originals again.
