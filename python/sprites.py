"""Sprites that show a replaced texture.

The game draws an illustration as a UI picture: only the part `textureRect` names, trimmed to the
outline of the original art, at `textureRect * texel size * downscaleMultiplier`. A Mod's picture
reaches beyond that outline and may have another size. The sprite then shows its whole rectangle.
Rectangle, pixels per unit, pivot and border stay, so nothing in the layout moves.

The engine derives the mesh coordinates from the positions, `uvTransform` and the same multiplier
while `settingsRaw` has no bit 7 (SpriteRenderData::CalculateUVsIfNeeded)."""
import struct

# Texture sides are padded to multiples of four, the rectangle keeps the picture's own. Some
# rectangles are a hair larger than their texture (1960.00012).
PADDING, ROUNDING = 4, 0.01


def frame(tree, size):
    """(width, height) of what a sprite shows, when that is the whole texture up to a narrow margin, or
    None when it is a piece of a sheet or has a border that must not be stretched."""
    rect = tree['m_Rect']
    width, height = rect['width'], rect['height']
    if any(tree['m_Border'].values()) or not width or not height:
        return None
    margins = (rect['x'], rect['y'], size[0] - rect['x'] - width, size[1] - rect['y'] - height)
    return (width, height) if all(-ROUNDING <= margin < PADDING for margin in margins) else None


def covers(tree, before, size):
    """What a picture of `size` stands for in place of a texture that measured `before`: (the sprite's
    width and height, the sides the picture has in the sprite's units, whether those are the texture's,
    with its margin). None when the sprite shows a piece.

    A picture taken out of the game has the margin of its texture, also when somebody enlarged it.
    Any other is the art itself and fills the rectangle."""
    texture = next((sides for sides in (before, size) if frame(tree, sides)), None)
    if texture is None:
        return None
    shown = frame(tree, texture)
    art = round(shown[0]), round(shown[1])
    if texture == art:
        return shown, texture, True
    fits = [sides for sides in (texture, art) if abs(size[0] * sides[1] / sides[0] - size[1]) <= .5]
    if len(fits) == 2:  # Both have the same shape.
        fits = [sides for sides in fits if size[0] % sides[0] == 0] or [art]
    return (shown, texture, True) if fits[:1] == [texture] else (shown, shown, False)


def show_whole(tree, scale, margin=True):
    """The sprite with its whole rectangle visible, on a texture `scale` times the original's size.
    Without the margin of the original the rectangle starts in the corner of the texture."""
    rect, render, unit = tree['m_Rect'], tree['m_RD'], tree['m_PixelsToUnits']
    width, height, pivot = rect['width'], rect['height'], tree['m_Pivot']
    x, y = (rect['x'], rect['y']) if margin else (0.0, 0.0)
    render['textureRect'] = {'x': x, 'y': y, 'width': width, 'height': height}
    render['textureRectOffset'] = {'x': 0.0, 'y': 0.0}
    render['downscaleMultiplier'] = float(scale)
    render['uvTransform'] = {'x': unit, 'y': x + pivot['x'] * width, 'z': unit, 'w': y + pivot['y'] * height}
    left, bottom = -pivot['x'] * width / unit, -pivot['y'] * height / unit
    right, top = left + width / unit, bottom + height / unit
    positions = ((left, top, 0.0), (right, top, 0.0), (left, bottom, 0.0), (right, bottom, 0.0))
    vertices, streams = render['m_VertexData'], {}
    for index, channel in enumerate(vertices['m_Channels']):
        if channel['dimension'] & 15:
            if index not in (0, 4) or channel['format']:
                raise ValueError('Unknown sprite mesh')
            streams.setdefault(channel['stream'], []).append((channel['offset'], index))
    data = b''
    for number in sorted(streams):
        data += bytes(-len(data) % 16)
        for position in positions:
            for _, index in sorted(streams[number]):
                data += struct.pack('<3f', *position) if index == 0 else bytes(8)
    vertices['m_VertexCount'], vertices['m_DataSize'] = len(positions), data
    triangles = struct.pack('<6H', 0, 1, 2, 2, 1, 3)
    render['m_IndexBuffer'] = list(triangles)
    part = render['m_SubMeshes'][0]
    part.update(firstByte=0, indexCount=6, baseVertex=0, firstVertex=0, vertexCount=len(positions))
    render['m_SubMeshes'] = [part]


def scale_only(tree, scale):
    """A sprite that is a piece of its texture keeps the piece on a texture of another size."""
    tree['m_RD']['downscaleMultiplier'] = float(scale)
