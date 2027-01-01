"""What a bundle says about its Spine models beside skeleton and atlas: what the game's camera
shows, how animations blend into each other, how slots are drawn."""
from functools import lru_cache
from pathlib import Path

from pc_layout import _current_file, game_roots, relative_path


def object_name(obj):
    """UnityPy can read the name without unpacking Sprite meshes or binary TextAsset scripts."""
    peek = getattr(obj, 'peek_name', None)
    name = peek() if peek is not None else None
    return name if name is not None else obj.read().m_Name


def camera_views(objects, trees, resolve):
    """What the game's camera shows of each dynamic illustration, by its skeleton TextAsset.

    The game renders the skeleton through a camera into a square texture (_maxSize, half its
    height _cameraSize in world units) and shows that texture _adjustes[0].size wide, moved by
    _adjustes[0].offset, on a 1920x1080 screen. The camera looks at the origin of the object that
    holds the skeleton; the skeleton data's scale gives world units per skeleton unit. The result
    is minX, minY, maxX, maxY in skeleton units, y up. Parts waiting outside it stay out."""
    views = {}
    for tree in trees.values():
        if '_cameraSize' not in tree:
            continue
        component = trees.get((tree.get('_skeleton') or {}).get('m_PathID')) if (tree.get('_skeleton') or {}).get('m_FileID') == 0 else None
        data = trees.get((component or {}).get('skeletonDataAsset', {}).get('m_PathID'))
        skeleton = resolve((data or {}).get('skeletonJSON'), 'TextAsset')
        holder = resolve((component or {}).get('m_GameObject'), 'GameObject')
        size, scale = float(tree.get('_cameraSize') or 0), float((data or {}).get('scale') or 0)
        if skeleton is None or holder is None or size <= 0 or scale <= 0:
            continue
        x = y = 0.0
        for entry in holder.read_typetree().get('m_Component', []):
            transform = resolve(entry.get('component'))
            if transform is not None and transform.type.name in ('Transform', 'RectTransform'):
                position = transform.read_typetree().get('m_LocalPosition', {})
                x, y = float(position.get('x', 0)), float(position.get('y', 0))
                break
        maximum = tree.get('_maxSize') or {}
        width, height = float(maximum.get('x') or 2048), float(maximum.get('y') or 2048)
        adjust = (tree.get('_adjustes') or [{}])[0]
        display = float((adjust.get('size') or {}).get('x') or width)
        offset = adjust.get('offset') or {}
        unit = size * 2 / scale / height
        shown = display / width
        half_width, half_height = min(1920 / shown, width) / 2, min(1080 / shown, height) / 2
        px = min(max(-float(offset.get('x', 0)) / shown, -width / 2 + half_width), width / 2 - half_width)
        py = min(max(-float(offset.get('y', 0)) / shown, -height / 2 + half_height), height / 2 - half_height)
        center_x, center_y = -x / scale + px * unit, -y / scale + py * unit
        views[skeleton.path_id] = [center_x - half_width * unit, center_y - half_height * unit, center_x + half_width * unit, center_y + half_height * unit]
    return views


def bundle_trees(objects):
    trees = {}
    for oid, obj in objects.items():
        if obj.type.name == 'MonoBehaviour':
            try:
                trees[oid] = obj.read_typetree()
            except Exception:
                pass
    return trees


def resolver(objects):
    def resolve(pointer, kind=None):
        if not isinstance(pointer, dict) or pointer.get('m_FileID') != 0:
            return None
        obj = objects.get(pointer.get('m_PathID'))
        return obj if obj is not None and (kind is None or obj.type.name == kind) else None
    return resolve


def model_settings(objects, trees, resolve):
    """By the path id of the skeleton: `view` (see camera_views), `mix` and `mixes` (default and
    per pair of animations, in seconds), `blend` (the blend modes with a material of their own),
    and of the component that draws it `tint` (dark colours), `pma` (vertex colours carry their
    alpha), `skin` and `speed`. What the bundle does not say is left out."""
    views = camera_views(objects, trees, resolve)
    owners = {}
    for tree in trees.values():
        reference = tree.get('skeletonDataAsset')
        if isinstance(reference, dict) and reference.get('m_FileID') == 0:
            owners.setdefault(reference.get('m_PathID'), []).append(tree)
    found = {}
    for oid, tree in trees.items():
        skeleton = resolve(tree.get('skeletonJSON'), 'TextAsset')
        if skeleton is None:
            continue
        facts = {}
        if 'defaultMix' in tree:
            facts['mix'] = float(tree['defaultMix'])
            facts['mixes'] = [[start, end, float(seconds)] for start, end, seconds in zip(tree.get('fromAnimation') or (), tree.get('toAnimation') or (), tree.get('duration') or ())]
        materials = tree.get('blendModeMaterials')
        if isinstance(materials, dict):
            facts['blend'] = [mode for mode in ('additive', 'multiply', 'screen') if materials.get(mode + 'Materials')]
        drawn = owners.get(oid, ())
        for name, field in (('tint', 'tintBlack'), ('pma', 'pmaVertexColors')):
            values = [component[field] for component in drawn if field in component]
            if values:
                facts[name] = bool(values[0])
        for component in drawn:
            if component.get('initialSkinName') not in (None, '', 'default'):
                facts['skin'] = component['initialSkinName']
            if component.get('timeScale') not in (None, 1, 1.0):
                facts['speed'] = float(component['timeScale'])
        view = views.get(skeleton.path_id)
        found[skeleton.path_id] = {**({'view': view} if view else {}), **facts}
    return found


@lru_cache(maxsize=32)
def _of_bundle(file, size, modified):
    from worker import bundle_records
    records, _, _, env = bundle_records(Path(file), return_env=True)
    by_id = {}
    for asset in env.assets:
        by_id.update(model_settings(asset.objects, bundle_trees(asset.objects), resolver(asset.objects)))
    models = {}
    for record in records:
        target = record['target'].lower()
        if record['kind'] == 'spine' and target.endswith(('.skel', '.json')) and '__id_' not in target:
            models[target.rsplit('.', 1)[0]] = by_id.get(record['object'].path_id, {})
    return models


def settings_of(roots, bundle):
    """The models of a bundle of the game by the names a conversion gives their skeletons, in lower
    case without extension."""
    file = next((file for root in roots if (file := _current_file(root, relative_path(bundle), roots))), None)
    if file is None:
        return {}
    stat = file.stat()
    return _of_bundle(str(file), stat.st_size, stat.st_mtime_ns)


def run(request):
    models = settings_of(game_roots(request.get('gamePath')), request['bundle'])
    return {'success': True, 'models': {name: {'view': None, **facts} for name, facts in models.items()}}
