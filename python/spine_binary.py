"""Writes a Spine 3.8 JSON skeleton in the binary form.

The game reads a skeleton as binary when its asset is named *.skel (spine-unity's SkeletonDataAsset),
whatever it contains, and nearly all are. Fields a JSON export leaves out get the defaults of the 3.8
JSON reader. The counterpart is spine.read_skeleton."""
import struct

from spine import ATTACHMENT_TYPES, BLEND_MODES, POSITION_MODES, ROTATE_MODES, SPACING_MODES, TRANSFORM_MODES

WHITE = 'ffffffff'


class Writer:
    def __init__(self, strings=None):
        self.data, self.strings = bytearray(), strings

    def byte(self, value):
        self.data.append(value & 0xFF)

    def boolean(self, value):
        self.data.append(1 if value else 0)

    def floats(self, *values):
        self.data += struct.pack(f'>{len(values)}f', *values)

    def varint(self, value, positive=True):
        value = int(value)
        if not positive:
            value = (value << 1) ^ (value >> 31)
        value &= 0xFFFFFFFF
        while value > 0x7F:
            self.data.append(value & 0x7F | 0x80)
            value >>= 7
        self.data.append(value)

    def string(self, value):
        if value is None:
            self.varint(0)
        else:
            raw = value.encode('utf-8')
            self.varint(len(raw) + 1)
            self.data += raw

    def ref(self, value):
        self.varint(0 if value is None else self.strings.setdefault(value, len(self.strings)) + 1)

    def color(self, value):
        value = (value or WHITE).lower()
        self.data += bytes.fromhex(value if len(value) == 8 else value + 'ff')

    def dark(self, value):
        self.data += b'\0' + bytes.fromhex(value[:6]) if value else b'\xff' * 4


def _place(names, value, what):
    if value not in names:
        raise ValueError(f'Spine skeleton names a missing {what}')
    return names[value]


def _curve(w, frame):
    """The way from a key to the next: linear, stepped, or a curve in one of its two spellings."""
    curve = frame.get('curve')
    if curve is None or curve == 'linear':
        w.byte(0)
    elif curve == 'stepped':
        w.byte(1)
    else:
        w.byte(2)
        w.floats(*(curve if isinstance(curve, list) else (curve, frame.get('c2', 0), frame.get('c3', 1), frame.get('c4', 1))))


def _frames(w, frames, write):
    w.varint(len(frames))
    for index, frame in enumerate(frames):
        write(frame)
        if index < len(frames) - 1:
            _curve(w, frame)


def _vertices(w, values, count):
    if len(values) == count * 2:
        w.boolean(False)
        w.floats(*values)
        return
    w.boolean(True)
    at = 0
    for _ in range(count):
        influences = int(values[at])
        at += 1
        w.varint(influences)
        for _ in range(influences):
            w.varint(values[at])
            w.floats(*values[at + 1:at + 4])
            at += 4
    if at != len(values):
        raise ValueError('Invalid weights in Spine skeleton')


def _attachment(w, key, item, slots):
    name = item.get('name', key)
    kind = item.get('type', 'region')
    if kind not in ATTACHMENT_TYPES:
        raise ValueError(f'Unknown Spine attachment {kind}')
    w.ref(None if name == key else name)
    w.byte(ATTACHMENT_TYPES.index(kind))
    path = item.get('path')
    if kind == 'region':
        w.ref(path)
        w.floats(item.get('rotation', 0), item.get('x', 0), item.get('y', 0), item.get('scaleX', 1), item.get('scaleY', 1), item.get('width', 32), item.get('height', 32))
        w.color(item.get('color'))
    elif kind == 'boundingbox':
        w.varint(item['vertexCount'])
        _vertices(w, item['vertices'], item['vertexCount'])
    elif kind == 'mesh':
        count = len(item['uvs']) // 2
        w.ref(path)
        w.color(item.get('color'))
        w.varint(count)
        w.floats(*item['uvs'])
        w.varint(len(item['triangles']))
        w.data += struct.pack(f">{len(item['triangles'])}H", *item['triangles'])
        _vertices(w, item['vertices'], count)
        w.varint(item.get('hull', 0))
    elif kind == 'linkedmesh':
        w.ref(path)
        w.color(item.get('color'))
        w.ref(item.get('skin'))
        w.ref(item['parent'])
        w.boolean(item.get('deform', True))
    elif kind == 'path':
        w.boolean(item.get('closed', False))
        w.boolean(item.get('constantSpeed', True))
        w.varint(item['vertexCount'])
        _vertices(w, item['vertices'], item['vertexCount'])
        w.floats(*item['lengths'][:item['vertexCount'] // 3])
    elif kind == 'point':
        w.floats(item.get('rotation', 0), item.get('x', 0), item.get('y', 0))
    else:
        w.varint(_place(slots, item['end'], 'slot'))
        w.varint(item['vertexCount'])
        _vertices(w, item['vertices'], item['vertexCount'])


def _skin(w, skin, slots, constraints):
    if constraints is not None:
        w.ref(skin['name'])
        for field, names in constraints:
            own = skin.get(field, [])
            w.varint(len(own))
            for name in own:
                w.varint(_place(names, name, field))
    attachments = {slot: items for slot, items in skin.get('attachments', {}).items() if items}
    w.varint(len(attachments))
    for slot, items in attachments.items():
        w.varint(_place(slots, slot, 'slot'))
        w.varint(len(items))
        for key, item in items.items():
            w.ref(key)
            _attachment(w, key, item, slots)


def write_skeleton(model, version):
    """The binary skeleton of a model in the structure of Spine's 3.8 JSON export."""
    strings = {}
    w = Writer(strings)
    head = model.get('skeleton', {})
    bones = {bone['name']: index for index, bone in enumerate(model['bones'])}
    slots = {slot['name']: index for index, slot in enumerate(model.get('slots', []))}

    w.varint(len(model['bones']))
    for index, bone in enumerate(model['bones']):
        w.string(bone['name'])
        if index:
            w.varint(_place(bones, bone['parent'], 'bone'))
        w.floats(*(bone.get(field, 1 if field.startswith('scale') else 0) for field in ('rotation', 'x', 'y', 'scaleX', 'scaleY', 'shearX', 'shearY', 'length')))
        w.varint(TRANSFORM_MODES.index(bone.get('transform', 'normal')))
        w.boolean(bone.get('skin', False))
    w.varint(len(slots))
    for slot in model.get('slots', []):
        w.string(slot['name'])
        w.varint(_place(bones, slot['bone'], 'bone'))
        w.color(slot.get('color'))
        w.dark(slot.get('dark'))
        w.ref(slot.get('attachment'))
        w.varint(BLEND_MODES.index(slot.get('blend', 'normal')))

    def constraint(item, targets, what):
        w.string(item['name'])
        w.varint(item.get('order', 0))
        w.boolean(item.get('skin', False))
        w.varint(len(item['bones']))
        for name in item['bones']:
            w.varint(_place(bones, name, 'bone'))
        w.varint(_place(targets, item['target'], what))

    lists = {field: model.get(field, []) for field in ('ik', 'transform', 'path')}
    w.varint(len(lists['ik']))
    for item in lists['ik']:
        constraint(item, bones, 'bone')
        w.floats(item.get('mix', 1), item.get('softness', 0))
        w.byte(1 if item.get('bendPositive', True) else -1)
        for field in ('compress', 'stretch', 'uniform'):
            w.boolean(item.get(field, False))
    w.varint(len(lists['transform']))
    for item in lists['transform']:
        constraint(item, bones, 'bone')
        w.boolean(item.get('local', False))
        w.boolean(item.get('relative', False))
        w.floats(*(item.get(field, 1 if field.endswith('Mix') else 0) for field in
                   ('rotation', 'x', 'y', 'scaleX', 'scaleY', 'shearY', 'rotateMix', 'translateMix', 'scaleMix', 'shearMix')))
    w.varint(len(lists['path']))
    for item in lists['path']:
        constraint(item, slots, 'slot')
        w.varint(POSITION_MODES.index(item.get('positionMode', 'percent')))
        w.varint(SPACING_MODES.index(item.get('spacingMode', 'length')))
        w.varint(ROTATE_MODES.index(item.get('rotateMode', 'tangent')))
        w.floats(*(item.get(field, 1 if field.endswith('Mix') else 0) for field in ('rotation', 'position', 'spacing', 'rotateMix', 'translateMix')))

    # Exports before 3.8 keep skins by name.
    skins = model.get('skins', [])
    if isinstance(skins, dict):
        skins = [{'name': name, 'attachments': attachments} for name, attachments in skins.items()]
    named = {field: {item['name']: index for index, item in enumerate(items)} for field, items in lists.items()}
    default = next((skin for skin in skins if skin['name'] == 'default'), None)
    others = [skin for skin in skins if skin is not default]
    # An empty default skin is not kept in the binary form, and everything counts from the first one kept.
    if default and not any(default.get('attachments', {}).values()):
        default = None
    if default:
        _skin(w, default, slots, None)
    else:
        w.varint(0)
    w.varint(len(others))
    for skin in others:
        _skin(w, skin, slots, [('bones', bones), *named.items()])
    order = {skin['name']: index for index, skin in enumerate([*([default] if default else []), *others])}

    events = model.get('events', {})
    w.varint(len(events))
    for name, event in events.items():
        w.ref(name)
        w.varint(event.get('int', 0), False)
        w.floats(event.get('float', 0))
        w.string(event.get('string', ''))
        w.string(event.get('audio'))
        if event.get('audio') is not None:
            w.floats(event.get('volume', 1), event.get('balance', 0))
    event_places = {name: index for index, name in enumerate(events)}

    def simple(fields):
        def write(frame):
            w.floats(frame.get('time', 0), *(frame.get(field, default) for field, default in fields))
        return write

    animations = model.get('animations', {})
    w.varint(len(animations))
    for name, animation in animations.items():
        w.string(name)
        timelines = {slot: lines for slot, lines in animation.get('slots', {}).items() if lines}
        w.varint(len(timelines))
        for slot, lines in timelines.items():
            w.varint(_place(slots, slot, 'slot'))
            w.varint(len(lines))
            for kind, frames in lines.items():
                if kind == 'attachment':
                    w.byte(0)
                    w.varint(len(frames))
                    for frame in frames:
                        w.floats(frame.get('time', 0))
                        w.ref(frame.get('name'))
                elif kind == 'color':
                    w.byte(1)
                    _frames(w, frames, lambda frame: (w.floats(frame.get('time', 0)), w.color(frame.get('color'))))
                elif kind == 'twoColor':
                    w.byte(2)
                    _frames(w, frames, lambda frame: (w.floats(frame.get('time', 0)), w.color(frame.get('light')), w.dark(frame['dark'])))
                else:
                    raise ValueError(f'Unknown Spine slot timeline {kind}')
        timelines = {bone: lines for bone, lines in animation.get('bones', {}).items() if lines}
        w.varint(len(timelines))
        for bone, lines in timelines.items():
            w.varint(_place(bones, bone, 'bone'))
            w.varint(len(lines))
            for kind, frames in lines.items():
                if kind not in ('rotate', 'translate', 'scale', 'shear'):
                    raise ValueError(f'Unknown Spine bone timeline {kind}')
                w.byte(('rotate', 'translate', 'scale', 'shear').index(kind))
                start = 1 if kind == 'scale' else 0
                _frames(w, frames, simple([('angle', 0)] if kind == 'rotate' else [('x', start), ('y', start)]))
        own = animation.get('ik', {})
        w.varint(len(own))
        for item, frames in own.items():
            w.varint(_place(named['ik'], item, 'IK constraint'))

            def ik(frame):
                w.floats(frame.get('time', 0), frame.get('mix', 1), frame.get('softness', 0))
                w.byte(1 if frame.get('bendPositive', True) else -1)
                w.boolean(frame.get('compress', False))
                w.boolean(frame.get('stretch', False))
            _frames(w, frames, ik)
        own = animation.get('transform', {})
        w.varint(len(own))
        for item, frames in own.items():
            w.varint(_place(named['transform'], item, 'transform constraint'))
            _frames(w, frames, simple([(field, 1) for field in ('rotateMix', 'translateMix', 'scaleMix', 'shearMix')]))
        own = animation.get('path', animation.get('paths', {}))
        w.varint(len(own))
        for item, lines in own.items():
            w.varint(_place(named['path'], item, 'path constraint'))
            w.varint(len(lines))
            for kind, frames in lines.items():
                w.byte(('position', 'spacing', 'mix').index(kind))
                _frames(w, frames, simple([('rotateMix', 1), ('translateMix', 1)] if kind == 'mix' else [(kind, 0)]))
        own = {skin: places for skin, places in animation.get('deform', {}).items() if any(places.values())}
        w.varint(len(own))
        for skin, places in own.items():
            w.varint(_place(order, skin, 'skin'))
            places = {slot: items for slot, items in places.items() if items}
            w.varint(len(places))
            for slot, items in places.items():
                w.varint(_place(slots, slot, 'slot'))
                w.varint(len(items))
                for key, frames in items.items():
                    w.ref(key)

                    def deform(frame):
                        values = frame.get('vertices') or []
                        w.floats(frame.get('time', 0))
                        w.varint(len(values))
                        if values:
                            w.varint(frame.get('offset', 0))
                            w.floats(*values)
                    _frames(w, frames, deform)
        frames = animation.get('drawOrder', animation.get('draworder', []))
        w.varint(len(frames))
        for frame in frames:
            w.floats(frame.get('time', 0))
            offsets = frame.get('offsets') or []
            w.varint(len(offsets))
            for item in offsets:
                w.varint(_place(slots, item['slot'], 'slot'))
                w.varint(item['offset'])
        frames = animation.get('events', [])
        w.varint(len(frames))
        for frame in frames:
            event = events.get(frame['name'], {})
            w.floats(frame.get('time', 0))
            w.varint(_place(event_places, frame['name'], 'event'))
            w.varint(frame.get('int', event.get('int', 0)), False)
            w.floats(frame.get('float', event.get('float', 0)))
            own_text = frame.get('string')
            w.boolean(own_text is not None)
            if own_text is not None:
                w.string(own_text)
            if event.get('audio') is not None:
                w.floats(frame.get('volume', event.get('volume', 1)), frame.get('balance', event.get('balance', 0)))

    front = Writer()
    front.string(head.get('hash'))
    front.string(version)
    front.floats(*(head.get(field, 0) or 0 for field in ('x', 'y', 'width', 'height')))
    front.boolean(False)  # The names, paths and edges only the editor needs are left out.
    front.varint(len(strings))
    for value in strings:
        front.string(value)
    return bytes(front.data + w.data)
