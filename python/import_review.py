"""Read-only review of a single, already partitioned import, before HD.

Only identical full payloads may skip automatically. A matching picture
with different companions must still be offered to the user.
"""
import hashlib
from pathlib import Path
from PIL import Image
import audio
import preview_groups as previews
import stock
from pc_layout import checked_file, game_roots, requested_bundles
from pictures import MAX_PIXELS
from texture_pairs import normalized


def inventory(version, expected=None):
    root = Path(version['source']).resolve(strict=True)
    if expected is not None and {normalized(row['target']) for row in version['bindings']} != expected.keys():
        return None
    result = {}
    for row in version['bindings']:
        name = normalized(row['target'])
        if name in result:
            raise ValueError('Ambiguous target')
        file = checked_file(root, row['file'])
        if name.endswith('.png'):
            with Image.open(file) as image:
                if image.is_animated or image.width * image.height > MAX_PIXELS:
                    raise ValueError('Unsupported texture')
                result[name] = stock.pixels(image)
        else:
            result[name] = previews._signature(file).hex()
    if not result:
        raise ValueError('No bound resources')
    return result


def baseline(game, logical):
    from worker import bundle_records
    if not game:
        return {}
    paths = dict(requested_bundles(game_roots(game), [logical]))
    if logical not in paths:
        return {}
    found = {}
    for record in bundle_records(paths[logical])[0]:
        name = normalized(record['target'])
        # The extension of a sound says how a file is written, nothing about the clip.
        names = [audio.stem(name) + suffix for suffix in audio.EXTENSIONS] if record['kind'] == 'audio' else [name]
        for name in names:
            found[name] = record if name not in found else None
    return found


def script(record):
    if record['kind'] == 'audio':
        from worker import clip_data
        return hashlib.sha256(clip_data(record['object'].read())).hexdigest()
    data = record['object'].read().m_Script
    raw = data.encode('utf-8', 'surrogateescape') if isinstance(data, str) else bytes(data)
    return hashlib.sha256(raw).hexdigest()


def compare_original(signatures, records, logical):
    from worker import texture_image
    if all(stock.matches(logical, k, v) for k, v in signatures.items()):
        return 'android'
    for key, signature in signatures.items():
        record = records.get(key)
        if not record:
            return None
        if record['kind'] == 'texture':
            if record.get('alphaAmbiguous'):
                return None
            # An opaque carrier alone is not proof that its effective
            # coverage matches a separate original mask.
            image = texture_image(record, bool(record.get('alphaObject')))
            if stock.pixels(image) != signature:
                return None
            del image
        elif record['kind'] not in ('spine', 'audio') or script(record) != signature:
            return None
    return 'pc'


def similar(source, other, kind, records):
    from worker import texture_image
    if not source:
        return None
    (names, scripts), pages = source
    model = kind in ('base', 'battle')
    if other is not None:
        (targets, peer_scripts), peers = other
        if targets != names:
            return None
        if model and scripts != peer_scripts and scripts and peer_scripts:
            import atlas_match
            if atlas_match.compare(source, other):
                return [[Image.open(peer[0]).size, Image.open(page[0]).size] for peer,page in zip(peers,pages)]
    else:
        peer_scripts = ()
    # Missing scripts inherit the matching game script. A different motion
    # takes precedence over a similar idle frame, in either direction.
    left, right = dict(scripts), dict(peer_scripts)
    for name in left.keys() | right.keys():
        if left.get(name) == right.get(name):
            continue
        original = records.get(name)
        if not original or original['kind'] != 'spine':
            return None
        digest = bytes.fromhex(script(original))
        if left.get(name, digest) != right.get(name, digest):
            return None
    dims = []
    for i, (key, page) in enumerate(zip(names, pages)):
        if other is not None:
            ma, mb = page[1], peers[i][1]
            same_mask = bool(ma and mb and previews._signature(ma[0]) == previews._signature(mb[0]))
            if (not (ma or mb) or same_mask and ma[1] == mb[1]) and previews._signature(page[0]) == previews._signature(peers[i][0]):
                # A different companion still needs a decision. Matching primary
                # files need only their dimensions, even on a multi-page atlas.
                with Image.open(page[0]) as image:
                    if image.is_animated or image.width * image.height > MAX_PIXELS:
                        return None
                    dims.append([image.size, image.size])
                continue
        a = previews._page(page)
        if other is None:
            record = records.get(key)
            if not record or record['kind'] != 'texture' or record.get('alphaAmbiguous'):
                return None
            b = texture_image(record, bool(record.get('alphaObject')))
            same_mask = False
        else:
            b = previews._page(peers[i])
        if not previews._match(a, b, same_mask, model):
            return None
        dims.append([b.size, a.size])
        del a, b
    return dims or None


def run(request):
    incoming, *others = request['versions']
    kind, logical = request['kind'], request['bundle']
    signatures = inventory(incoming)
    if all(stock.matches(logical,k,v) for k,v in signatures.items()):
        return dict(success=True, status='identical', origin='android')
    # Look for exact versions before raising any near match, including
    # a newer or disabled version elsewhere in this part.
    for index, peer in enumerate(others):
        try:
            if signatures == inventory(peer, signatures):
                return dict(success=True, status='identical', index=index)
        except (OSError, ValueError, KeyError):
            continue
    try:
        records = baseline(request.get('gamePath'), logical)
        if records and compare_original(signatures, records, logical):
            return dict(success=True, status='identical', origin='pc')
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        records = {}
    if kind in ('illustration','dynamic','base','battle','story'):
        source = previews._sources(incoming, kind)
        for index, peer in enumerate(others):
            try:
                other = previews._sources(peer, kind)
                dims = other and similar(source, other, kind, records)
                if dims:
                    return dict(success=True, status='similar', index=index, sizes=dims)
            except (OSError, ValueError, KeyError):
                continue
        if records:
            dims = similar(source, None, kind, records)
            if dims:
                return dict(success=True, status='similar', origin='pc', sizes=dims)
    return dict(success=True, status='new')
