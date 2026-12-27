"""Bounded bottom-k sketches and content-defined chunks shared across formats."""

import heapq
from hashlib import sha256

import numpy as np
from xxhash import xxh3_64_intdigest as hash64

LIMIT = 4096
MASK = (1 << 64) - 1


def retain(values, limit=LIMIT):
    if len(values) > limit:
        keep = heapq.nsmallest(limit, values)
        values.clear()
        values.update(keep)


def chunks(data, bits=10):
    """Use an unaligned 8-byte rolling window, independent of offsets and file boundaries."""
    previous = 0
    view = memoryview(data)
    # A high product bit depends on all eight bytes. Limit scratch space per scan.
    for start in range(0, len(data) - 7, 1 << 20):
        count = min(1 << 20, len(data) - 7 - start)
        windows = np.ndarray((count,), "<u8", buffer=view, offset=start, strides=(1,))
        anchors = np.flatnonzero((windows * np.uint64(0x9E3779B185EBCA87)) >> (64 - bits) == 1)
        for pos in anchors:
            end = start + int(pos) + 8
            if end - previous >= 64:
                yield view[previous:end]
                previous = end
    if len(data) - previous >= 64:
        yield view[previous:]


def chunk_hashes(data, bits, output):
    for block in chunks(data, bits):
        if len(block) <= (16 << bits) and len(set(block[:96])) >= 12:
            output.add(hash64(block))
            if len(output) >= LIMIT * 2:
                retain(output)


def fingerprint(parts):
    return sha256(b"".join(sorted(set(parts)))).hexdigest()


def sample(values, count=LIMIT):
    return sorted(values)[:count]


def overlap(a, b):
    """Compare only the common sampling range when either side was truncated."""
    cutoff = min(a[-1] if len(a) == LIMIT else MASK, b[-1] if len(b) == LIMIT else MASK)
    left = set(a) if not a or a[-1] <= cutoff else {k for k in a if k <= cutoff}
    right = set(b) if not b or b[-1] <= cutoff else {k for k in b if k <= cutoff}
    common = len(left & right)
    small = min(len(left), len(right))
    return {
        "hits": common,
        "samples": small,
        "contain": common / max(1, small),
        "dice": 2 * common / max(1, len(left) + len(right)),
    }
