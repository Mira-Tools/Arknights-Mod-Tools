"""Writes the ncnn networks in models/ from their published weights. Development only: needs torch, onnx and numpy.

python convert.py swin <noise0_scale2x.pth> models/<name>     waifu2x swin_unet_v3 art, 2x (nagadomi/nunif, MIT)
python convert.py artcnn <ArtCNN_C4F32.onnx> models/<name>    ArtCNN, one channel, 2x (Artoriuz/ArtCNN, MIT)

Weights are stored as fp16. Output borders are not cropped: the engine gives each tile a margin instead.
"""
import struct
import sys
from pathlib import Path

import numpy as np


class Network:
    def __init__(self):
        self.layers, self.data, self.blobs = [], [], 0

    def blob(self):
        self.blobs += 1
        return str(self.blobs - 1)

    def add(self, kind, inputs, params='', outputs=1):
        out = [self.blob() for _ in range(outputs)]
        self.layers.append((kind, inputs, out, params))
        return out[0] if outputs == 1 else out

    def weights(self, array, half=True):
        """Tagged fp16, or plain fp32 for biases and norm scales."""
        array = np.ascontiguousarray(array).ravel()
        raw = struct.pack('<I', 0x01306B47) + array.astype('<f2').tobytes() if half else array.astype('<f4').tobytes()
        self.data.append(raw + b'\0' * (-len(raw) % 4))

    def conv(self, x, weight, bias=None, stride=1, pad=0, activation=''):
        out, _, k, _ = weight.shape
        y = self.add('Convolution', [x], f'0={out} 1={k} 3={stride} 4={pad} 5={int(bias is not None)} 6={weight.size}{activation}')
        self.weights(weight)
        if bias is not None:
            self.weights(bias, False)
        return y

    def edge(self, x, n):
        return self.add('Padding', [x], f'0={n} 1={n} 2={n} 3={n} 4=1')

    def write(self, target):
        lines = []
        for i, (kind, inputs, outputs, params) in enumerate(self.layers):
            lines.append(' '.join([kind, f'l{i}', str(len(inputs)), str(len(outputs)), *inputs, *outputs, params]).rstrip())
        Path(target).with_suffix('.param').write_text(f'7767517\n{len(lines)} {self.blobs + 2}\n' + '\n'.join(lines) + '\n', 'ascii', newline='\n')
        Path(target).with_suffix('.bin').write_bytes(b''.join(self.data))


def swin(source, target):
    import torch
    saved = torch.load(source, map_location='cpu', weights_only=True)
    assert saved['name'] == 'waifu2x.swin_unet_v3_2x' and not saved['kwargs'].get('gate')
    w = {k.removeprefix('unet.'): v.float().numpy() for k, v in saved['state_dict'].items()}
    used = set()

    def get(name):
        used.add(name)
        return w[name]
    net = Network()

    def split(x, n=2):
        return net.add('Split', [x], outputs=n)

    def norm(x, weight):
        y = net.add('ChannelNorm', [x], f'0={weight.size}')
        net.weights(1 + weight, False)
        return y

    def mlp(x, name):
        a, b = split(x)
        y = net.conv(norm(a, get(name + '.norm.weight')), get(name + '.w1.weight'), get(name + '.w1.bias'))
        y = net.edge(net.add('GatedUnit', [y]), 1)
        return net.add('BinaryOp', [b, net.conv(y, get(name + '.w2.weight'), get(name + '.w2.bias'))], '0=0')

    def attention(x, name, shift):
        a, b = split(x)
        y = net.conv(norm(a, get(name + '.norm1.weight')), get(name + '.mha.mha.qkv_proj.weight')[..., None, None])
        q, k = get(name + '.rope.q_norm.weight'), get(name + '.rope.k_norm.weight')
        y = net.add('WindowAttention', [y], f'0={q.size} 1=8 2={shift}')
        net.weights(1 + q, False)
        net.weights(1 + k, False)
        return net.add('BinaryOp', [b, net.conv(y, get(name + '.mha.mha.head_proj.weight')[..., None, None], get(name + '.mha.mha.head_proj.bias'))], '0=0')
    net.layers.append(('Input', [], ['in0'], ''))
    src, x = net.add('Split', ['in0'], outputs=2)
    x = net.add('Silu', [net.conv(net.edge(x, 2), get('emb.0.weight'), get('emb.0.bias'))])
    x = net.conv(x, get('emb.2.weight'), get('emb.2.bias'))
    for i in range(2):
        x = mlp(x, f'res1_1.blocks.{i}.conv')
    skip, x = split(x)
    x = net.conv(net.edge(x, 1), get('down1.conv.weight'), get('down1.conv.bias'), stride=2)
    for i in range(8):
        x = mlp(attention(x, f'wac2.blocks.{i}', 4 if i % 2 == 0 else 0), f'wac2.blocks.{i}.mlp')
    x = net.add('Concat', [net.add('Interp', [x], '0=1 1=2.0 2=2.0'), skip])
    x = net.conv(net.edge(x, 1), get('up1.fuse.weight'), get('up1.fuse.bias'))
    for i in range(3):
        x = mlp(x, f'res1_2.blocks.{i}.conv')
    scale = get('to_image.scale_bias')[0]
    x = net.add('PixelShuffle', [net.conv(x, get('to_image.proj.weight') * scale, get('to_image.proj.bias') * scale)], '0=2')
    net.layers.append(('BinaryOp', [net.add('Interp', [src], '0=2 1=2.0 2=2.0'), x], ['out0'], '0=0'))
    assert used == set(w), set(w) - used
    net.write(target)


def artcnn(source, target):
    import onnx
    from onnx import numpy_helper
    graph = onnx.load(source).graph
    values = {i.name: numpy_helper.to_array(i) for i in graph.initializer}
    nodes = []
    for n in graph.node:
        kind, inputs, output = n.op_type, list(n.input), n.output[0]
        if kind == 'Mul':  # x * sigmoid(x)
            assert nodes[-1][0] == 'Sigmoid' and set(inputs) == {nodes[-1][1][0], nodes[-1][2]}
            nodes[-1] = 'Silu', nodes[-1][1], output
        elif kind == 'Relu':  # merged into the convolution before it
            assert nodes[-1][0] == 'Conv' and nodes[-1][2] == inputs[0]
            nodes[-1] = 'ConvRelu', nodes[-1][1], output
        elif kind != 'Clip':
            nodes.append((kind, inputs, output))
    readers = {}
    for _, inputs, _ in nodes:
        for i in inputs:
            readers[i] = readers.get(i, 0) + 1
    net, where = Network(), {}
    net.layers.append(('Input', [], ['in0'], ''))

    def put(name, blob):
        # ncnn blobs have one reader each
        where[name] = list(net.add('Split', [blob], outputs=readers[name])) if readers.get(name, 0) > 1 else [blob]
    put('input', 'in0')
    for kind, inputs, output in nodes:
        x = where[inputs[0]].pop()
        if kind.startswith('Conv'):
            weight = values[inputs[1]]
            put(output, net.conv(x, weight, values[inputs[2]], pad=weight.shape[-1] // 2, activation=' 9=1' if kind == 'ConvRelu' else ''))
        elif kind == 'Silu':
            put(output, net.add('Silu', [x]))
        elif kind == 'Add':
            put(output, net.add('BinaryOp', [x, where[inputs[1]].pop()], '0=0'))
        elif kind == 'DepthToSpace':  # one output channel: DCR and CRD agree
            put(output, net.add('PixelShuffle', [x], '0=2'))
        else:
            raise ValueError(kind)
    kind, inputs, _, params = net.layers[-1]
    net.layers[-1] = (kind, inputs, ['out0'], params)
    net.blobs -= 1
    net.write(target)


if __name__ == '__main__':
    {'swin': swin, 'artcnn': artcnn}[sys.argv[1]](sys.argv[2], sys.argv[3])
