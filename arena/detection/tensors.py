"""Data-only tensor readers for supported inline model formats."""

import json
import math
import re
import struct
from itertools import pairwise

import numpy as np

from .onnx import bfloat
from .onnx import onnx as onnx

RAPFI = b"\x6a\xcc\xd8\xac"
MIX9 = 0x84E275F6
MIX9_SIZE = 12_409_180
PACKED = 10 << 20
UNPACKED = 16 << 20
EXPANDED_SIZE = MIX9_SIZE - PACKED + UNPACKED


def expanded_mix9(data):
    if len(data) != EXPANDED_SIZE:
        return False
    probe = np.frombuffer(data, "<i2", UNPACKED // 2)[::1021]
    return probe.min() >= -512 and probe.max() <= 511 and np.unique(probe).size >= 64


def mix9(data, *, expanded=False, canonical=None):
    """Compare the same signed codes and lookup table in either layout."""
    for index in range(32):
        if expanded:
            codes = np.frombuffer(data, "<i2", 1 << 18, index * (1 << 19))
        else:
            words = np.frombuffer(data, "u1", 5 << 16, index * (5 << 16)).reshape(-1, 5).astype(np.int16)
            bits = (words[:, :4] | (words[:, 1:] << 8)) >> np.array([0, 2, 4, 6], dtype=np.int16)
            codes = (((bits & 1023) ^ 512) - 512).ravel()
        if canonical is not None:
            canonical.update(codes.astype("<i2", copy=False))
        yield (4096, 64), codes
    offset = UNPACKED if expanded else PACKED
    if canonical is not None:
        # Include every trailing parameter, not just the sampled lookup table.
        canonical.update(data[offset:])
    yield (2, 442503), np.frombuffer(data, "<u2", 2 * 442503, offset)


def rapfi(blob, canonical=None):
    _, arch, _, _, description = struct.unpack_from("<5I", blob)
    offset = 20 + description
    if description > 1 << 20 or offset >= len(blob):
        raise ValueError("Invalid model header")
    data = memoryview(blob)[offset:]
    if arch == MIX9:
        if len(data) != MIX9_SIZE:
            raise ValueError("Unexpected Mix9 model size")
        yield from mix9(data, canonical=canonical)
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


DTYPES = {
    "FLOAT32": "<f4",
    "FLOAT16": "<f2",
    "F32": "<f4",
    "F16": "<f2",
    "BF16": "<u2",
    "F64": "<f8",
    "I8": "i1",
    "U8": "u1",
    "I16": "<i2",
    "U16": "<u2",
    "I32": "<i4",
    "U32": "<u4",
    "I64": "<i8",
    "U64": "<u8",
    "BOOL": "?",
}


def indexed(blob, *, alpha=False):
    """Read the inline tensor ranges of AlphaGomoku and Safetensors, never external data."""
    view = memoryview(blob)
    if alpha:
        size = blob.find(b"\n}\n", 0, 1 << 20)
        if size < 0:
            raise ValueError("Missing graph header")
        start = size + 3
        graph = json.loads(blob[:start])["model"]
        nodes = graph if isinstance(graph, list) else graph["nodes"]
        entries = (
            (param["binary_offset"], None, param)
            for node in nodes
            for key in ("weights", "bias")
            if (param := node["layer"].get(key, {}).get("param")) and param.get("shape")
        )
    else:
        size = struct.unpack_from("<Q", blob)[0]
        start = size + 8
        if not 0 < size <= 1 << 20 or start > len(blob):
            raise ValueError("Invalid Safetensors header")
        header = json.loads(blob[8:start])
        if not isinstance(header, dict):
            raise ValueError("Invalid tensor index")
        entries = ((*param["data_offsets"], param) for key, param in header.items() if key != "__metadata__")
    previous = 0
    for offset, end, param in sorted(entries, key=lambda item: item[0]):
        shape = tuple(param["shape"])
        if len(shape) > 32 or any(type(x) is not int or not 0 <= x <= len(view) for x in shape):
            raise ValueError("Invalid dimension")
        dtype = DTYPES[param["dtype"]]
        count = math.prod(shape)
        stop = offset + count * np.dtype(dtype).itemsize
        if offset < previous or start + stop > len(view) or (end is not None and end != stop):
            raise ValueError("Invalid tensor span")
        previous = stop
        values = np.frombuffer(view, dtype, count, start + offset)
        yield shape, bfloat(values) if param["dtype"] == "BF16" else values
