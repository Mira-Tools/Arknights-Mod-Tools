"""Real UnityFS bundles with made-up content: textures in a stream file, sprites, skeletons with
their materials, sounds. Written from the format, so a build can be tried from end to end."""
import copy
import hashlib
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT / 'vendor/UnityPy'), str(ROOT / '.cache/packages')]

from PIL import Image, ImageDraw
from UnityPy.enums import ClassIDType
from UnityPy.helpers.Tpk import get_typetree_node
from UnityPy.helpers.TypeTreeHelper import write_typetree
from UnityPy.helpers.TypeTreeNode import TypeTreeNode
from UnityPy.helpers.UnityVersion import UnityVersion
from UnityPy.streams import EndianBinaryWriter

UNITY = '2021.3.39f1'
WINDOWS, ANDROID = 19, 13
PRIMITIVES = {'bool': False, 'float': 0.0, 'double': 0.0, 'string': '', 'TypelessData': b''}


def node(name):
    return get_typetree_node(ClassIDType[name], UnityVersion.from_str(UNITY))


def empty(tree):
    """The value of a type with nothing in it."""
    if tree.m_Type in PRIMITIVES:
        return PRIMITIVES[tree.m_Type]
    children = tree.m_Children
    if not children:
        return 0
    if children[0].m_Type == 'Array':
        return []
    if tree.m_Type == 'pair':
        return tuple(empty(child) for child in children)
    return {child.m_Name: empty(child) for child in children}


def merged(value, changes):
    for key, change in changes.items():
        if key not in value:
            raise KeyError(key)
        value[key] = merged(value[key], change) if isinstance(change, dict) and isinstance(value[key], dict) else change
    return value


def child_of(tree, *path):
    for name in path:
        tree = next(child for child in tree.m_Children if child.m_Name == name)
    return tree


def named(tree, name, level=1):
    """A copy of a part of a type under another name."""
    def visit(source, depth, own=None):
        return TypeTreeNode(depth, source.m_Type, own or source.m_Name, source.m_ByteSize, source.m_Version,
                            [visit(child, depth + 1) for child in source.m_Children], source.m_TypeFlags or 0, None, 0, source.m_MetaFlag or 0, 0)
    return visit(tree, level, name)


def script(fields):
    """The type of a MonoBehaviour with these fields: name -> 'pointer', 'pointers' or 'float'."""
    pointer = child_of(node('Material'), 'm_Shader')
    pointers = child_of(node('AssetBundle'), 'm_PreloadTable')
    kinds = {'pointer': pointer, 'pointers': pointers, 'float': child_of(node('Sprite'), 'm_PixelsToUnits')}
    root = named(node('MonoBehaviour'), 'Base', 0)
    root.m_Children = [*root.m_Children, *(named(kinds[kind], name) for name, kind in fields.items())]
    return root


def pointer(path_id):
    return {'m_FileID': 0, 'm_PathID': path_id}


class FakeFile:
    """What the type tree writer asks of a file."""
    def __init__(self):
        self.version = UnityVersion.from_str(UNITY)


class Bundle:
    def __init__(self, name, platform=WINDOWS):
        self.name, self.platform = name, platform
        self.cab = 'CAB-' + hashlib.md5(name.encode()).hexdigest()
        self.types, self.objects, self.containers = [], [], []
        self.streams = {}
        self.next = 100

    def add(self, kind, values, path_id=None, fields=None):
        """An object of a class, or of a script with `fields`. Returns its path id."""
        tree = script(fields) if fields else node(kind)
        key = kind, tuple(sorted(fields.items())) if fields else None
        index = next((i for i, (known, _, _) in enumerate(self.types) if known == key), None)
        if index is None:
            index = len(self.types)
            self.types.append((key, ClassIDType[kind].value, tree))
        if path_id is None:
            self.next += 1
            path_id = -self.next * 7919
        self.objects.append((path_id, index, merged(empty(tree), values)))
        return path_id

    def stream(self, data, suffix='.resS'):
        """Puts data into a stream file and returns where the engine finds it."""
        file = self.cab + suffix
        body = self.streams.setdefault(file, bytearray())
        body.extend(b'\0' * (-len(body) % 16))
        offset = len(body)
        body.extend(data)
        return {'path': f'archive:/{self.cab}/{file}', 'offset': offset, 'size': len(data)}

    def texture(self, name, image, *, format='BC7', inline=False):
        import etcpak
        width, height = image.size
        flipped = image.convert('RGBA').transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes()
        data = etcpak.compress_bc7(flipped, width, height, None) if format == 'BC7' else flipped
        place = {'image data': data} if inline else {'m_StreamData': self.stream(data)}
        return self.add('Texture2D', {'m_Name': name, 'm_Width': width, 'm_Height': height, 'm_CompleteImageSize': len(data),
                                      'm_TextureFormat': 25 if format == 'BC7' else 4, 'm_MipCount': 1, 'm_ImageCount': 1, 'm_TextureDimension': 2,
                                      'm_TextureSettings': {'m_FilterMode': 1, 'm_Aniso': 1, 'm_WrapU': 1, 'm_WrapV': 1, 'm_WrapW': 1}, 'm_ColorSpace': 1, **place})

    def sprite(self, name, texture, size, visible=None, ppu=100.0, place=(0, 0)):
        """A sprite trimmed to `visible` (x, y, width, height from below), as the game's are. `place`:
        where its rectangle starts in the texture."""
        x, y, w, h = visible or (0, 0, *size)
        left, bottom = (x - size[0] / 2) / ppu, (y - size[1] / 2) / ppu
        right, top = left + w / ppu, bottom + h / ppu
        positions = struct.pack('<12f', left, top, 0, right, top, 0, left, bottom, 0, right, bottom, 0)
        channels = [{'stream': int(i == 4), 'offset': 0, 'format': 0, 'dimension': {0: 3, 4: 2}.get(i, 0)} for i in range(14)]
        return self.add('Sprite', {
            'm_Name': name, 'm_Rect': {'x': float(place[0]), 'y': float(place[1]), 'width': float(size[0]), 'height': float(size[1])}, 'm_PixelsToUnits': ppu,
            'm_Pivot': {'x': 0.5, 'y': 0.5}, 'm_Extrude': 1,
            'm_RD': {'texture': pointer(texture), 'textureRect': {'x': float(place[0] + x), 'y': float(place[1] + y), 'width': float(w), 'height': float(h)},
                     'textureRectOffset': {'x': float(x), 'y': float(y)}, 'atlasRectOffset': {'x': -1.0, 'y': -1.0}, 'settingsRaw': 64,
                     'uvTransform': {'x': ppu, 'y': place[0] + size[0] / 2, 'z': ppu, 'w': place[1] + size[1] / 2}, 'downscaleMultiplier': 1.0,
                     'm_SubMeshes': [{**empty(child_of(node('Sprite'), 'm_RD', 'm_SubMeshes').m_Children[0].m_Children[1]), 'indexCount': 6, 'vertexCount': 4}],
                     'm_IndexBuffer': list(struct.pack('<6H', 0, 1, 2, 2, 1, 3)),
                     'm_VertexData': {'m_VertexCount': 4, 'm_Channels': channels, 'm_DataSize': positions + b'\0' * 32}}})

    def text(self, name, data):
        return self.add('TextAsset', {'m_Name': name, 'm_Script': data if isinstance(data, str) else data.decode('utf-8', 'surrogateescape')})

    def material(self, name, main, alpha=None):
        def slot(texture):
            return {'m_Texture': pointer(texture), 'm_Scale': {'x': 1.0, 'y': 1.0}, 'm_Offset': {'x': 0.0, 'y': 0.0}}
        slots = [('_MainTex', slot(main)), *([('_AlphaTex', slot(alpha))] if alpha else [])]
        return self.add('Material', {'m_Name': name, 'm_SavedProperties': {'m_TexEnvs': slots}})

    def model(self, name, skeleton, atlas, textures, holder=None):
        """A skeleton with its atlas and the materials of its pages."""
        skeleton, atlas = self.text(name + '.skel', skeleton), self.text(name + '.atlas', atlas)
        materials = [self.material(name, *pair) for pair in textures]
        atlas = self.add('MonoBehaviour', {'m_Name': name + '_Atlas', 'atlasFile': pointer(atlas), 'materials': [pointer(one) for one in materials]},
                         fields={'atlasFile': 'pointer', 'materials': 'pointers'})
        data = self.add('MonoBehaviour', {'m_Name': name + '_SkeletonData', 'skeletonJSON': pointer(skeleton), 'atlasAssets': [pointer(atlas)], 'scale': 0.01},
                        fields={'skeletonJSON': 'pointer', 'atlasAssets': 'pointers', 'scale': 'float'})
        if holder:
            owner = self.add('GameObject', {'m_Name': holder})
            self.add('MonoBehaviour', {'m_GameObject': pointer(owner), 'skeletonDataAsset': pointer(data)}, fields={'skeletonDataAsset': 'pointer'})
        return data

    def clip(self, name, data, seconds=1.0, frequency=48000, channels=1):
        place = self.stream(data, '.resource')
        return self.add('AudioClip', {'m_Name': name, 'm_LoadType': 0, 'm_Channels': channels, 'm_Frequency': frequency, 'm_BitsPerSample': 16,
                                      'm_Length': seconds, 'm_PreloadAudioData': True, 'm_CompressionFormat': 1, 'm_Legacy3D': True,
                                      'm_Resource': {'m_Source': place['path'], 'm_Offset': place['offset'], 'm_Size': place['size']}})

    def container(self, path, *path_ids):
        """An asset of the bundle, with everything it loads."""
        self.containers.append((path, path_ids))

    def assets_file(self):
        table, rows = [], []
        for path, ids in self.containers:
            rows.append((path, {'preloadIndex': len(table), 'preloadSize': len(ids), 'asset': pointer(ids[0])}))
            table += [pointer(one) for one in ids]
        self.objects = [item for item in self.objects if item[0] != 1]
        self.add('AssetBundle', {'m_Name': self.name, 'm_AssetBundleName': self.name, 'm_PreloadTable': table, 'm_Container': rows}, path_id=1)
        meta, data = EndianBinaryWriter(endian='<'), EndianBinaryWriter(endian='<')
        meta.write_string_to_null(UNITY)
        meta.write_int(self.platform)
        meta.write_boolean(True)
        meta.write_int(len(self.types))
        for key, number, tree in self.types:
            meta.write_int(number)
            meta.write_boolean(False)
            meta.write_short(0 if number == 114 else -1)
            if number == 114:
                meta.write_bytes(hashlib.md5(repr(key).encode()).digest())
            meta.write_bytes(hashlib.md5(b'old' + repr(key).encode()).digest())
            for index, part in enumerate(tree.traverse()):
                part.m_Index = index
                for field in ('m_ByteSize', 'm_Version', 'm_TypeFlags', 'm_MetaFlag', 'm_RefTypeHash'):
                    if getattr(part, field) is None:
                        setattr(part, field, 0)
            tree.dump_blob(meta, 22)
            meta.write_int_array([], True)
        meta.write_int(len(self.objects))
        for path_id, index, value in sorted(self.objects, key=lambda item: item[0]):
            body = EndianBinaryWriter(endian='<')
            write_typetree(value, self.types[index][2], body)
            meta.align_stream(4)
            meta.write_long(path_id)
            meta.write_long(data.Position)
            meta.write_u_int(len(body.bytes))
            meta.write_int(index)
            data.write_bytes(body.bytes)
            data.align_stream(8)
        for _ in range(3):  # scripts, externals, reference types
            meta.write_int(0)
        meta.write_string_to_null('')
        start = (48 + meta.Length + 15) // 16 * 16
        header = struct.pack('>4I4xIqqq', 0, 0, 22, 0, meta.Length, start + data.Length, start, 0)
        return (header + meta.bytes).ljust(start, b'\0') + data.bytes

    def bytes(self):
        files = [(self.cab, 4, self.assets_file()), *((name, 0, bytes(body)) for name, body in self.streams.items())]
        body, places = b'', []
        for name, flags, data in files:
            places.append(struct.pack('>qqI', len(body), len(data), flags) + name.encode() + b'\0')
            body += data
        info = b'\0' * 16 + struct.pack('>iIIHi', 1, len(body), len(body), 0, len(places)) + b''.join(places)
        head = b'UnityFS\0' + struct.pack('>I', 8) + b'5.x.x\0' + UNITY.encode() + b'\0'
        start = (len(head) + 20 + 15) // 16 * 16
        size = start + len(info) + len(body)
        return (head + struct.pack('>qIII', size, len(info), len(info), 0x40)).ljust(start, b'\0') + info + body

    def write(self, file):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(self.bytes())
        return file


def drawing(size, seed=0, alpha=True):
    """A synthetic picture: smooth colours, hard outlines and a clear surrounding."""
    import random
    chance = random.Random(seed)
    width, height = size
    image = Image.new('RGBA', size, (0, 0, 0, 0) if alpha else (30, 60, 90, 255))
    draw = ImageDraw.Draw(image)
    for _ in range(12):
        x, y, r = chance.randrange(width // 4, width * 3 // 4), chance.randrange(height // 4, height * 3 // 4), chance.randrange(4, min(size) // 5)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=(*(chance.randrange(256) for _ in range(3)), 255), outline=(20, 16, 30, 255), width=2)
    return image


def atlas_text(name, size, regions=1):
    lines = ['', name + '.png', f'size: {size[0]},{size[1]}', 'format: RGBA8888', 'filter: Linear,Linear', 'repeat: none']
    for index in range(regions):
        lines += [f'part{index}', '  rotate: false', f'  xy: {index * 8}, 0', '  size: 8, 8', '  orig: 8, 8', '  offset: 0, 0', '  index: -1']
    return '\n'.join(lines) + '\n'


def deep(value):
    return copy.deepcopy(value)
