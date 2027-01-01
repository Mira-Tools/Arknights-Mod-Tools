"""What a Mod's skeletons lack of what the game plays on its own: animations, events, bones, and
animations of another length. Facts only: many Mods change these on purpose."""
from collections import OrderedDict
from pathlib import Path

import convert
import spine
import worker
from pc_layout import checked_file, game_roots, game_version

# One frame of the game at 30 per second.
TOLERANCE = 1 / 30
MAX_FACTS = 256
_facts = OrderedDict()


def duration(value):
    """The time of the last key of an animation, whatever its timeline."""
    if isinstance(value, dict):
        return max([float(value.get('time') or 0) if not isinstance(value.get('time'), (dict, list)) else 0.0,
                    *(duration(item) for item in value.values() if isinstance(item, (dict, list)))], default=0.0)
    return max((duration(item) for item in value if isinstance(item, (dict, list))), default=0.0) if value else 0.0


def facts(data):
    """Names and lengths of a skeleton. The game's own are asked for again with every version."""
    key = hash(data)
    if key in _facts:
        _facts.move_to_end(key)
        return _facts[key]
    header = spine._header(data)
    model = spine.read_json_skeleton(data) if header and header[1] else spine.read_skeleton(data)
    result = {'bones': {bone['name'] for bone in model['bones']}, 'slots': {slot['name'] for slot in model.get('slots', ())},
              'animations': {name: (duration(animation), {event['name'] for event in animation.get('events', ())}) for name, animation in model.get('animations', {}).items()}}
    _facts[key] = result
    if len(_facts) > MAX_FACTS:
        _facts.popitem(last=False)
    return result


def compare(game, mod):
    found = {
        'missingAnimations': sorted(game['animations'].keys() - mod['animations'].keys()),
        'addedAnimations': sorted(mod['animations'].keys() - game['animations'].keys()),
        'missingBones': sorted(game['bones'] - mod['bones']),
        'missingSlots': len(game['slots'] - mod['slots']),
        'missingEvents': [], 'durations': []}
    for name in sorted(game['animations'].keys() & mod['animations'].keys()):
        (length, events), (own, held) = game['animations'][name], mod['animations'][name]
        found['missingEvents'] += [{'animation': name, 'event': event} for event in sorted(events - held)]
        if abs(length - own) > TOLERANCE:
            found['durations'].append({'animation': name, 'game': round(length, 3), 'mod': round(own, 3)})
    return {key: value for key, value in found.items() if value}


def check(version, baseline):
    root = Path(version['source']).resolve(strict=True)
    models = []
    for binding in version['bindings']:
        target = binding.get('target') or binding['file'].rsplit('/', 1)[-1]
        if not target.lower().endswith(('.skel', '.json')) or target.lower().endswith('.objects.json'):
            continue
        row = {'target': target, 'bundle': binding.get('bundle')}
        try:
            data = checked_file(root, binding['file']).read_bytes()
            item = {'target': target, 'bundle': binding.get('bundle'), 'kind': 'loose', 'asset': binding.get('name') or target, 'source': binding['file']}
            if binding.get('pathId') is not None:
                item.update(pathId=int(binding['pathId']), type=binding.get('type'))
            choices = baseline.find(item)
            if len(choices) != 1 or choices[0]['kind'] != 'spine':
                row['status'] = 'unmatched'
            else:
                original = convert.script_bytes(choices[0]['object'])
                if data == original:
                    row['status'] = 'same'
                else:
                    spine.for_game(data, original)
                    differences = compare(facts(original), facts(data))
                    row.update(status='differs' if differences else 'compatible', **differences)
        except (ValueError, KeyError, IndexError, OSError) as error:
            row.update(status='unreadable', error=worker.failure(error)['error'])
        models.append(row)
    return models


def run(request):
    roots = game_roots(request.get('gamePath'))
    baseline = convert.Baseline(roots, requested=[binding['bundle'] for version in request['versions'] for binding in version['bindings'] if binding.get('bundle')])
    versions = []
    for done, version in enumerate(request['versions'], 1):
        try:
            versions.append({'id': version.get('id'), 'models': check(version, baseline)})
        except (OSError, ValueError) as error:
            versions.append({'id': version.get('id'), 'models': [], **{key: value for key, value in worker.failure(error).items() if key != 'success'}})
        # Versions of one part follow each other. Only the bundle just read is likely to be asked for again.
        while len(baseline.bundles) > 4:
            oldest = next(iter(baseline.bundles))
            for kept in (baseline.bundles, baseline.envs, baseline.files):
                kept.pop(oldest, None)
            baseline.answers.clear()
        worker.progress('skeletons', done, len(request['versions']))
    return {'success': True, 'gameVersion': game_version(roots), 'versions': versions}
