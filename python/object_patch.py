"""Changes a Mod bundle makes to objects that are neither pictures, skeletons nor sounds.

An object has the same path id in the Android and the PC bundle, and unmodified pairs agree in every
field listed here: 5362 shared objects of nine bundles gave no false difference. Newer game versions add
fields, so only fields both sides have are compared. Only what is seen is ever carried over. Scripts
also hold the values of battles, so for them the list names each field; nothing else passes."""
import base64
import math

VECTOR = ('x', 'y', 'z')
TRANSFORM = ('m_LocalPosition', 'm_LocalRotation', 'm_LocalScale')
FIELDS = {
    'Transform': TRANSFORM,
    'RectTransform': (*TRANSFORM, 'm_AnchorMin', 'm_AnchorMax', 'm_AnchoredPosition', 'm_SizeDelta', 'm_Pivot'),
    'GameObject': ('m_IsActive',),
    'SpriteRenderer': ('m_Enabled', 'm_Color', 'm_FlipX', 'm_FlipY', 'm_SortingOrder'),
    'MeshRenderer': ('m_Enabled', 'm_SortingOrder'),
    'Sprite': ('m_Rect', 'm_PixelsToUnits', 'm_Pivot', 'm_Border'),
    'Material': ('m_SavedProperties.m_Floats', 'm_SavedProperties.m_Colors'),
    'MonoBehaviour': (
        # A UI picture; a model's place, size and look; the camera of a dynamic illustration; faces of a story figure.
        'm_Enabled', 'm_Color', 'scale', 'timeScale', 'initialSkinName', '_animationName', 'startingAnimation', 'loop', 'startingLoop',
        '_cameraSize', '_maxSize', '_adjustes', 'FacePos', 'FaceSize', 'spriteGroups'),
}
# A mesh is replaced as a whole.
WHOLE = ('Mesh',)
LARGEST = 32 * 1024 * 1024


def _is_pointer(value):
    return isinstance(value, dict) and value.keys() == {'m_FileID', 'm_PathID'}


def _pairs(value):
    """Material properties and other maps are lists of (name, value)."""
    return isinstance(value, list) and value and all(isinstance(item, (tuple, list)) and len(item) == 2 and isinstance(item[0], str) for item in value)


def _same(first, second):
    if isinstance(first, float) or isinstance(second, float):
        return first == second or abs(first - second) <= 1e-5 * max(1.0, abs(first), abs(second))
    return first == second


def _differences(mod, own, path, found):
    if _is_pointer(mod) or _is_pointer(own):
        return
    if isinstance(mod, dict) and isinstance(own, dict):
        for name in mod.keys() & own.keys():
            _differences(mod[name], own[name], f'{path}.{name}', found)
    elif _pairs(mod) or _pairs(own):
        theirs = dict(own) if own else {}
        for name, value in mod:
            if name in theirs:
                _differences(value, theirs[name], f'{path}.{name}', found)
    elif isinstance(mod, (list, tuple)) and isinstance(own, (list, tuple)):
        if len(mod) == len(own):
            for index, (left, right) in enumerate(zip(mod, own)):
                _differences(left, right, f'{path}.{index}', found)
    elif isinstance(mod, (bool, int, float, str)) and type(mod) in (type(own), int, float, bool) and not _same(mod, own):
        if not isinstance(mod, float) or math.isfinite(mod):
            found[path] = mod


def _field(tree, path):
    for name in path.split('.'):
        if not isinstance(tree, dict) or name not in tree:
            return None
        tree = tree[name]
    return tree


def _by_id(env):
    """Objects by path id. A scene bundle has several files that count from one: nothing to go by."""
    assets = list(env.assets)
    return assets[0].objects if len(assets) == 1 else {}


def collect(mod, original):
    """The document of what a Mod bundle changes compared with the PC original, or None."""
    theirs, own, rows = _by_id(mod), _by_id(original), []
    for path_id in sorted(theirs.keys() & own.keys()):
        obj, base = theirs[path_id], own[path_id]
        kind = obj.type.name
        if kind != base.type.name or (kind not in FIELDS and kind not in WHOLE):
            continue
        try:
            changed, before = obj.read_typetree(), base.read_typetree()
        except Exception:
            continue  # A script without its type.
        name = changed.get('m_Name', '')
        if name != before.get('m_Name', ''):
            continue
        row = {'pathId': str(path_id), 'type': kind, 'name': name}
        if kind in WHOLE:
            stream = changed.get('m_StreamData') or {}
            raw = obj.get_raw_data()
            same_layout = obj.serialized_type.old_type_hash == base.serialized_type.old_type_hash
            if raw != base.get_raw_data() and same_layout and not stream.get('path') and not (before.get('m_StreamData') or {}).get('path') and len(raw) <= LARGEST:
                rows.append({**row, 'data': base64.b64encode(raw).decode('ascii')})
            continue
        found = {}
        for field in FIELDS[kind]:
            left, right = _field(changed, field), _field(before, field)
            if left is not None and right is not None:
                _differences(left, right, field, found)
        if found:
            rows.append({**row, 'set': found})
    return {'schemaVersion': 1, 'objects': rows} if rows else None


def _assign(tree, path, value, kind):
    names = path.split('.')
    if not any(path == field or path.startswith(field + '.') for field in FIELDS[kind]):
        raise ValueError('Unsupported object value: ' + path)
    for position, name in enumerate(names):
        last = position == len(names) - 1
        if _pairs(tree):
            index = next((i for i, (key, _) in enumerate(tree) if key == name), None)
            if index is None:
                return False
            if last:
                tree[index] = name, _like(value, tree[index][1])
                return True
            tree = tree[index][1]
        elif isinstance(tree, (list, tuple)):
            index = int(name)
            if not 0 <= index < len(tree):
                return False
            if last:
                tree[index] = _like(value, tree[index])
                return True
            tree = tree[index]
        elif isinstance(tree, dict) and name in tree and not _is_pointer(tree[name]):
            if last:
                tree[name] = _like(value, tree[name])
                return True
            tree = tree[name]
        else:
            return False
    return False


def _like(value, present):
    """The value in the type the field has. JSON does not tell 1 from 1.0."""
    if isinstance(present, (dict, list, tuple)) or isinstance(value, (dict, list)):
        raise ValueError('Unsupported object value')
    if isinstance(present, bool):
        return bool(value)
    if isinstance(present, float):
        if not math.isfinite(float(value)):
            raise ValueError('Unsupported object value')
        return float(value)
    return type(present)(value)


def apply(env, document, trees):
    """Writes a document into an original. Returns the objects it changed. `trees` holds the values
    of changed objects: reading one again gives the original's, and another document may follow."""
    if not isinstance(document, dict) or document.get('schemaVersion') != 1 or not isinstance(document.get('objects'), list) or len(document['objects']) > 20000:
        raise ValueError('Invalid object values')
    own, changed = _by_id(env), []
    for row in document['objects']:
        obj = own.get(int(row['pathId']))
        kind = row['type']
        # The game may have replaced the object since. Its own is right then.
        if obj is None or obj.type.name != kind:
            continue
        if kind in WHOLE:
            raw = base64.b64decode(row['data'], validate=True)
            if obj.peek_name() == row.get('name', ''):
                obj.set_raw_data(raw)
                changed.append(obj)
            continue
        if kind not in FIELDS or not isinstance(row.get('set'), dict):
            raise ValueError('Unsupported object values: ' + str(kind))
        oid = obj.assets_file.name, obj.path_id
        tree = trees.get(oid) or obj.read_typetree()
        if tree.get('m_Name', '') != row.get('name', ''):
            continue
        if any([_assign(tree, path, value, kind) for path, value in row['set'].items()]):
            obj.save_typetree(tree)
            trees[oid] = tree
            changed.append(obj)
    return changed
