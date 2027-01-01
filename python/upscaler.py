"""Client of ArkUpscale.exe (native/upscale/server.cpp), the one process that enlarges pictures for all workers.

The process that starts first owns the server: start() puts the pipe's name into the environment, which the pool's
processes inherit. Each process, and each thread in it, has a connection of its own.
"""
import atexit
import json
import os
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

QUALITY, FAST = 0, 1
STRAIGHT, PREMULTIPLIED, IGNORE_ALPHA = 0, 1, 2
_VARIABLE = 'ARK_UPSCALE_PIPE'
_local = threading.local()
_server = None


class UpscaleError(RuntimeError):
    pass


def folder():
    if getattr(sys, 'frozen', False):
        return Path(sys._MEIPASS) / 'upscale'
    return Path(__file__).resolve().parents[1] / 'dist/upscale'


def start(cache=None, device=None):
    """Start the server unless this process or its parent has. False when it is not part of this build."""
    global _server
    if os.environ.get(_VARIABLE):
        return True
    exe = folder() / 'ArkUpscale.exe'
    if not exe.is_file():
        return False
    name = f'ArkUpscale-{uuid.uuid4().hex}'
    command = [str(exe), '--models', str(folder() / 'models'), '--pipe', name]
    if cache:
        command += ['--cache', str(cache)]
    if device is not None:
        command += ['--device', str(device)]
    _server = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    if _server.stdout.readline().strip() != b'ready':
        stop()
        return False
    os.environ[_VARIABLE] = name
    atexit.register(stop)
    return True


def stop():
    global _server
    close()
    if _server:
        os.environ.pop(_VARIABLE, None)
        _server.stdin.close()
        _server.stdout.close()
        try:
            _server.wait(5)
        except subprocess.TimeoutExpired:
            _server.kill()
        _server = None


def close():
    """Ends this thread's connection. What it is waiting for is cancelled."""
    if pipe := getattr(_local, 'pipe', None):
        _local.pipe = None
        pipe.close()


def _connect():
    if not (name := os.environ.get(_VARIABLE)):
        raise UpscaleError('The upscaler is not running')
    deadline = time.monotonic() + 10
    while True:
        try:
            return open('\\\\.\\pipe\\' + name, 'r+b', buffering=0)
        except FileNotFoundError:
            raise UpscaleError('The upscaler is not running') from None
        except OSError as error:  # busy: the server is about to offer the next connection
            if time.monotonic() > deadline:
                raise UpscaleError('The upscaler does not answer') from error
            time.sleep(.01)


def _ask(kind, width=0, height=0, pixels=b'', scale=2, mode=QUALITY, alpha=STRAIGHT, bc7=False, flip=False, regions=(), progress=None):
    if not getattr(_local, 'pipe', None):
        _local.pipe = _connect()
    pipe = _local.pipe

    def read(size):
        data, at = bytearray(size), 0
        view = memoryview(data)
        while at < size:
            got = pipe.readinto(view[at:])
            if not got:
                raise OSError('The upscaler ended')
            at += got
        return data
    try:
        for part in (struct.pack('<4s2I9i', b'ARKQ', 1, kind, width, height, scale, mode, alpha, int(bc7), int(flip), len(regions), 0),
                     b''.join(struct.pack('<4i', *region) for region in regions), pixels):
            view = memoryview(part)
            while len(view):
                view = view[pipe.write(view):]
        while True:
            magic, _, status, size = struct.unpack('<4sIiI', read(16))
            if magic != b'ARKR':
                raise OSError('Unexpected answer')
            data = read(size)
            if status == 2:
                if progress:
                    progress(struct.unpack('<i', data)[0])
            elif status:
                raise UpscaleError(data.decode('utf-8', 'replace'))
            else:
                return data
    except BaseException as error:
        if not isinstance(error, UpscaleError):
            close()
        if isinstance(error, OSError):
            raise UpscaleError(str(error)) from error
        raise


def describe():
    return json.loads(_ask(3))


def enlarge(pixels, width, height, **options):
    """RGBA8 rows, top first, to rows or, with bc7, to blocks. options: scale, mode, alpha, regions, bc7, flip, progress."""
    return _ask(1, width, height, pixels, **options)


def encode_bc7(pixels, width, height, flip=False):
    return _ask(2, width, height, pixels, flip=flip)
