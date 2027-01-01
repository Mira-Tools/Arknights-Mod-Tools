"""The stream files of a bundle (.resS of textures, .resource of sounds) with some contents replaced.

Contents that stay keep their place, so no object but the replaced ones has to be written again.
New contents go where old ones were, or to the end. What is left of an old place becomes zeros,
which take no room in the compressed bundle."""
import hashlib

from UnityPy.streams import EndianBinaryReader

ALIGNMENT = 16


class Streams:
    def __init__(self, bundle):
        self.bundle, self.files, self.waiting = bundle, {}, []

    def _name(self, path):
        name = path.rsplit('/', 1)[-1]
        if not path.startswith('archive:/') or name not in self.bundle.files:
            raise ValueError('Unexpected stream file')
        return name

    def holds(self, path):
        return bool(path) and path.startswith('archive:/') and path.rsplit('/', 1)[-1] in self.bundle.files

    def replace(self, path, offset, size, data, placed):
        """Frees a place and has `data` put into the same file. `placed(offset)` hears where."""
        name = self._name(path)
        if name not in self.files:
            self.files[name] = bytearray(self.bundle.files[name].view), []
        body, free = self.files[name]
        if offset < 0 or size < 0 or offset + size > len(body):
            raise ValueError('Invalid stream range')
        body[offset:offset + size] = bytes(size)
        # The gap up to the next content belongs to nobody.
        free.append((offset, min(len(body), -(-(offset + size) // ALIGNMENT) * ALIGNMENT)))
        self.waiting.append((name, data, placed))

    def finish(self):
        for body, free in self.files.values():
            free.sort()
            joined = []
            for start, end in free:
                if joined and start <= joined[-1][1]:
                    joined[-1] = joined[-1][0], max(end, joined[-1][1])
                else:
                    joined.append((start, end))
            free[:] = joined
        # The largest first, each into the smallest place it fits.
        for name, data, placed in sorted(self.waiting, key=lambda item: -len(item[1])):
            body, free = self.files[name]
            fits = [(end - start, start, end) for start, end in free if end - start >= len(data)]
            if fits:
                _, offset, end = min(fits)
                free.remove((offset, end))
                after = -(-(offset + len(data)) // ALIGNMENT) * ALIGNMENT
                if after < end:
                    free.append((after, end))
                body[offset:offset + len(data)] = data
            else:
                # A free place at the end can grow.
                last = next(((start, end) for start, end in free if end >= len(body)), None)
                if last:
                    free.remove(last)
                    del body[last[0]:]
                body.extend(bytes(-len(body) % ALIGNMENT))
                offset = len(body)
                body.extend(data)
            placed(offset)
        for name, (body, free) in self.files.items():
            tail = next((start for start, end in free if end >= len(body)), None)
            if tail is not None:
                del body[tail:]
            stream = EndianBinaryReader(body)
            stream.flags = getattr(self.bundle.files[name], 'flags', 0)
            self.bundle.files[name] = stream
            self.bundle.mark_changed()
        self.waiting.clear()

    def digest(self, path, offset, size):
        """The hash of a content in a file that others are replaced in, or None for other files."""
        name = path.rsplit('/', 1)[-1]
        return hashlib.sha256(self.bundle.files[name].view[offset:offset + size]).digest() if self.holds(path) and name in self.files else None
