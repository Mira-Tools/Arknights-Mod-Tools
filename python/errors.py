"""Failures the manager can act on, and what an answer says about any failure.

Whatever is left out is listed with a `code` the manager has a text for (worker-contract: "Codes").
The message beside it is for a log."""
import contextlib
import os
import re
import struct
import traceback
import zlib

# What reading a damaged picture, skeleton or sound can raise.
DAMAGE = (ValueError, OSError, SyntaxError, LookupError, TypeError, AttributeError, EOFError, ArithmeticError, RecursionError, struct.error, zlib.error)


def text(error):
    """The message of an error. That of a KeyError alone is only the key, and the address of an
    object differs with every run."""
    message, kind = str(error), type(error).__name__
    if isinstance(error, (LookupError, AttributeError, TypeError)):
        message = f'{kind}: {message}'
    return re.sub(r'<?([\w.]+) object at 0x[0-9A-Fa-f]+>?', r'\1', message or kind)[:1000]


def code_of(error, otherwise='failed'):
    code = getattr(error, 'code', None)
    return code if isinstance(code, str) else otherwise


class Reason(ValueError):
    """What is wrong with a file, where more can be said than that it cannot be read."""
    def __init__(self, code, message, file=None):
        super().__init__(message)
        self.code, self.file = code, file

    def __reduce__(self):
        return type(self), (self.code, str(self), self.file)


class Failure(ValueError):
    """Ends the request. `code` names a cause the caller can do something about."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code

    def __reduce__(self):
        # Build processes hand their errors to the worker.
        return type(self), (self.code, str(self))


class BadInput(Failure):
    """A file of one Mod that cannot be used. The other Mods have nothing to do with it."""
    def __init__(self, mod, file, reason, code):
        super().__init__(code, f'{file}: {reason}')
        self.mod, self.file, self.reason = mod, file, reason

    def __reduce__(self):
        return type(self), (self.mod, self.file, self.reason, self.code)

    def row(self):
        return {'mod': self.mod, 'code': self.code, 'error': self.reason[:1000], 'file': self.file, 'missing': [], 'ambiguous': []}


class GameFileDamaged(Failure):
    """An original of the game that cannot be read. No Mod is to blame."""
    def __init__(self, bundle, reason):
        super().__init__('gameFileDamaged', f'{bundle}: {reason}')
        self.bundle, self.reason = bundle, reason

    def __reduce__(self):
        return type(self), (self.bundle, self.reason)


@contextlib.contextmanager
def reading(bundle):
    """Around work that depends on nothing but an original of the game."""
    try:
        yield
    except (Failure, MemoryError):
        raise
    except Exception as error:
        raise GameFileDamaged(bundle, text(error)) from error


def answer(error):
    """The answer of a request that failed: what, which kind of error, and where it was raised."""
    origin = error
    while isinstance(origin, (Reason, BadInput, GameFileDamaged)) and origin.__cause__ is not None:
        origin = origin.__cause__
    frames = traceback.extract_tb(origin.__traceback__)
    result = {'success': False, 'error': text(error), 'errorType': type(origin).__name__}
    if frames:
        last = frames[-1]
        result['where'] = f'{os.path.basename(last.filename)}:{last.lineno} {last.name}'
    if isinstance(getattr(error, 'code', None), str):
        result['code'] = error.code
    result.update({field: value for field in ('mod', 'file', 'bundle') if (value := getattr(error, field, None)) and isinstance(error, (Reason, Failure))})
    return result
