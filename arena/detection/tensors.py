"""Non-executing readers for the tensor formats used by Rapfi and KataGomo."""

import math
import re
import struct
from itertools import pairwise

import numpy as np

RAPFI = b"\x6a\xcc\xd8\xac"
MIX9 = 0x84E275F6
MIX9_SIZE = 12_409_180
ONNX_TYPES = {1: "<f4", 2: "u1", 3: "i1", 4: "<u2", 5: "<i2", 10: "<f2", 11: "<f8"}


def varint(data, pos):
    value = 0
    for shift in range(0, 64, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError("Bad varint")


def fields(data):
    """Walk length-delimited protobuf fields. Never follow external tensor paths."""
    pos = 0
    for _ in range(200_000):
        if pos == len(data):
            return
        key, pos = varint(data, pos)
        field, wire = divmod(key, 8)
        if not field or wire not in (0, 1, 2, 5):
            raise ValueError("Bad field")
        if wire == 0:
            value, pos = varint(data, pos)
        else:
            if wire == 2:
                size, pos = varint(data, pos)
            else:
                size = 4 if wire == 5 else 8
            if pos + size > len(data):
                raise ValueError("Truncated message")
            value = data[pos : pos + size]
            pos += size
        yield field, value
    raise ValueError("Too many fields")


def onnx(blob):
    graph = next((v for k, v in fields(memoryview(blob)) if k == 7), None)
    if not isinstance(graph, memoryview):
        raise TypeError("Missing graph")
    for field, tensor in fields(graph):
        if field != 5 or not isinstance(tensor, memoryview):
            continue
        dims, dtype, raw = [], None, None
        for key, val in fields(tensor):
            if key == 1:
                if isinstance(val, int):
                    dims.append(val)
                else:
                    pos = 0
                    while pos < len(val):
                        if len(dims) >= 32:
                            raise ValueError("Excessive rank")
                        dim, pos = varint(val, pos)
                        dims.append(dim)
            elif key == 2 and isinstance(val, int):
                dtype = ONNX_TYPES.get(val)
            elif key in (4, 9) and isinstance(val, memoryview):
                raw = val
            if len(dims) > 32:
                raise ValueError("Excessive rank")
        if dtype and raw and math.prod(dims) * np.dtype(dtype).itemsize == len(raw):
            yield tuple(dims), np.frombuffer(raw, dtype=dtype)


def mix9(data):
    """Decode the two little-endian signed 10-bit codebooks in bounded batches."""
    for start in range(0, 10 << 20, 5 << 16):
        words = np.frombuffer(data, "u1", 5 << 16, start).reshape(-1, 5).astype(np.int16)
        codes = (words[:, :4] | (words[:, 1:] << 8)) >> np.array([0, 2, 4, 6], dtype=np.int16)
        yield (2, 65536, 64), (((codes & 1023) ^ 512) - 512).ravel()
    yield (2, 442503), np.frombuffer(data, "<u2", 2 * 442503, 10 << 20)


def rapfi(blob):
    _, arch, _, _, description = struct.unpack_from("<5I", blob)
    offset = 20 + description
    if description > 1 << 20 or offset >= len(blob):
        raise ValueError("Invalid model header")
    data = memoryview(blob)[offset:]
    if arch == MIX9 and len(data) >= MIX9_SIZE:
        yield from mix9(data)
    else:
        yield (arch, len(data)), np.frombuffer(data, "i1")


def kata(blob):
    # Native exports use @BIN@ before each float array. Strip the next
    # printable header and align the remaining data to complete floats.
    markers = []
    for match in re.finditer(rb"@BIN@", blob):
        if len(markers) >= 65536:
            raise ValueError("Too many tensors")
        markers.append(match.start())
    for pos, end in pairwise([*markers, len(blob)]):
        start = pos + 5
        tail = blob[max(start, end - 512) : end]
        header = re.search(rb"\n[\x20-\x7e\r\n]*\Z", tail)
        if header:
            end -= len(tail) - header.start()
        n = (end - start) // 4
        if n >= 128:
            yield (n,), np.frombuffer(blob, "<f4", n, start)


def plausible(values):
    with np.errstate(all="ignore"):
        sample = np.abs(values.astype(np.float32))
        return (
            (sample < 1e3).mean() > 0.999
            and ((sample > 1e-7) & (sample < 8)).mean() > 0.65
            and np.unique(sample[:512]).size >= 32
        )


def raw_type(blob):
    for dtype in ("<f4", "<f2"):
        values = np.frombuffer(blob, dtype, count=len(blob) // np.dtype(dtype).itemsize)
        # Sparse or pruned first layers need not look like later tensors.
        offsets = np.linspace(0, len(values) - 2048, 5, dtype=int)
        if sum(plausible(values[i : i + 2048]) for i in offsets) >= 3:
            return dtype
    return None
