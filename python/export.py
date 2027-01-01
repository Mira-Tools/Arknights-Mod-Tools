"""A part of the game, or a version of a Mod, as a folder an author can work on: pictures with
their mask merged, atlas and skeleton, sounds as WAV or Ogg. The bindings beside them name the
objects by path id, so the edited folder can be imported as it is."""
from pathlib import Path, PurePosixPath

import convert
import fsb5
import pictures
import worker
from pc_layout import checked_file, game_roots, game_version, relative_path
from quality import has_straight_alpha, page_enabled
from texture_pairs import normalized

SOUNDS = ('.wav', '.ogg', '.mp3', '.fsb')


def belongs(target, part):
    """Whether a target is of a part, named as the manager does: role::outfit, or picture::name."""
    role, _, outfit = part.partition('::')
    if role == 'dynamic':
        return True
    if role == 'picture':
        name = normalized(target).removesuffix('.png').removesuffix('[alpha]')
        return outfit.casefold() in (name, name.split('__texture_')[-1])
    return not page_enabled([part], target)


def model_of(target):
    """The name the files of one Spine model share."""
    import preview
    stem = PurePosixPath(normalized(target)).stem.removesuffix('[alpha]')
    return preview.ATLAS.sub('', preview.PAGE.sub('', stem))


class Exporter:
    def __init__(self, output, roots, several):
        self.output, self.roots, self.several = output, roots, several
        self.rows, self.files, self.warnings = [], [], []

    def write(self, record, bundle, origin, content, suffix=None, **facts):
        name = record['target'] if suffix is None else PurePosixPath(record['target']).stem + suffix
        folder = PurePosixPath(bundle).stem + '/' if self.several else ''
        file = self.output / (folder + worker.safe_name(name))
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        relative = file.relative_to(self.output).as_posix()
        row = {'file': relative, 'bundle': bundle, 'target': name, 'pathId': str(record['pathId']), 'type': record['type'], 'name': record['asset']}
        self.rows.append(row)
        self.files.append({'file': relative, 'target': name, 'bundle': bundle, 'kind': record['kind'], 'origin': origin, 'bytes': len(content), **facts})

    def original(self, records, bundle, chosen):
        """Writes objects of the game. A mask goes into the pictures that use it and nowhere else."""
        merged, alone = set(), set()
        for record in records:
            alpha = record.get('alphaObject')
            if record['kind'] == 'texture' and alpha is not None:
                fine = chosen(record) and not record.get('alphaAmbiguous') and record.get('alphaTransformCompatible', True)
                (merged if fine else alone).add(id(alpha))
        for record in records:
            if not chosen(record) or id(record['object']) in merged - alone or record.get('earlierName'):
                continue
            try:
                if record['kind'] == 'texture':
                    alpha = record.get('alphaObject')
                    picture = worker.texture_image(record, alpha is not None and id(alpha) in merged - alone)
                    self.write(record, bundle, 'game', pictures.png_bytes(picture), width=picture.width, height=picture.height,
                               **({'premultiplied': True} if picture.getchannel('A').getextrema()[0] < 255 and not has_straight_alpha(picture) else {}))
                elif record['kind'] == 'audio':
                    data = worker.clip_data(record['object'].read())
                    suffix, sound = fsb5.decode(data) if data[:4] == b'FSB5' else (convert.audio.sniff(data), data)
                    self.write(record, bundle, 'game', sound if suffix else data, suffix or '.fsb')
                else:
                    self.write(record, bundle, 'game', convert.script_bytes(record['object']))
            except (ValueError, OSError) as error:
                self.warnings.append({'code': 'notExported', 'file': bundle, 'asset': record['target'], 'detail': str(error)[:240]})

    def version(self, root, bindings, baseline, complete):
        """Writes a Mod's own files, and from the game what its models lack."""
        items, refused = convert.loose_items(root, sorted(bindings), bindings)
        self.warnings += [{'code': 'unsupportedFile', 'file': file} for file in refused]
        items = convert.pair_masks(convert.bind_sounds(root, items, baseline, set()), baseline)
        held, models = set(), {}
        examination = convert.Examination(baseline, lambda plan, content: None)
        for item in items:
            choices = item.get('linked') or baseline.find(item)
            bundle = item.get('bundle')
            if not choices or not bundle:
                self.warnings.append({'code': 'unmatched', 'file': item['source'], 'asset': item['target']})
                continue
            record = choices[0]
            picture, content = examination.loose(item, item['target'])
            self.write(record, bundle, 'mod', content if picture is None else pictures.png_bytes(picture),
                       suffix=PurePosixPath(item['target']).suffix if item.get('sound') else None)
            held.add(id(record['object']))
            if record.get('alphaObject') is not None:
                held.add(id(record['alphaObject']))
            models.setdefault(bundle, set()).add(model_of(record['target']))
        self.warnings += examination.warnings
        for bundle, names in models.items() if complete else ():
            records = baseline.bundle(bundle).all
            skeletons = {model_of(record['target']) for record in records if record['kind'] == 'spine'}
            self.original(records, bundle, lambda record: id(record['object']) not in held and model_of(record['target']) in names & skeletons)


def export(request):
    """`bundle` with an optional `part`: from the game. `source` with `bindings`: a version."""
    roots = game_roots(request.get('gamePath'))
    if not roots:
        raise ValueError('Select Arknights.exe')
    source = Path(request['source']).resolve(strict=True) if request.get('source') else None
    output = convert.checked_output(request, source) if source else Path(request['output']).resolve()
    if output.exists() or output.is_relative_to(Path(request['gamePath']).resolve().parent):
        raise ValueError('Output must be a new directory outside the game')
    baseline = convert.Baseline(roots)
    if source:
        bindings = {}
        for row in request['bindings']:
            bindings[checked_file(source, row['file'])] = {**row, 'bundle': relative_path(row['bundle'])}
        exporter = Exporter(output, roots, len({row['bundle'].casefold() for row in bindings.values()}) > 1)
        exporter.version(source, bindings, baseline, request.get('complete') is not False)
    else:
        bundle = relative_path(request['bundle'])
        if not baseline.file(bundle):
            raise ValueError(f'The game has no bundle {bundle}')
        part = (request.get('part') or '').removeprefix(bundle).removeprefix('::')
        exporter = Exporter(output, roots, False)
        exporter.original(baseline.bundle(bundle).all, bundle, lambda record: '__id_' not in record['target'] and (not part or belongs(record['target'], part)))
    if not exporter.files:
        raise ValueError('Nothing to export')
    convert.write_bindings(output, exporter.rows, convert.bound_assets(roots, exporter.rows))
    return {'success': True, 'gameVersion': game_version(roots), 'files': exporter.files, 'warnings': baseline.warnings + exporter.warnings}
