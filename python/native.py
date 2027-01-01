"""The compiled helpers of the worker. A source checkout without the native build runs without them."""
import ctypes
import sys
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def library():
    if getattr(sys, 'frozen', False):
        return ctypes.CDLL(str(Path(sys._MEIPASS) / 'SpineScale.dll'))
    dll = Path(__file__).resolve().parents[1] / 'build/native/SpineScale.dll'
    return ctypes.CDLL(str(dll)) if dll.is_file() else None


@lru_cache(maxsize=None)
def function(name, result, *arguments):
    """A function of the library, or None when it is not there."""
    found = getattr(library(), name, None)
    if found is not None:
        found.restype, found.argtypes = result, arguments
    return found
