"""Decode the independent LZX data pages of CE execute-in-place modules."""

import ctypes as c
from functools import lru_cache

import machine


@lru_cache(maxsize=1)
def _decoder(library):
    expand = c.CDLL(str(library)).ce_expand
    expand.restype = c.c_int
    expand.argtypes = [c.c_char_p, c.c_size_t, c.c_void_p, c.c_size_t]
    return expand


def expand(raw, size):
    length = int.from_bytes(raw[:3], "little")
    if length > size:
        raise ValueError("invalid CE page table")
    out = c.create_string_buffer(length)
    if _decoder(machine.NATIVE)(bytes(raw), len(raw), out, length):
        raise ValueError("invalid compressed CE section")
    return out.raw
