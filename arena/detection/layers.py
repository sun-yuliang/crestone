"""Small order sketches of dense tensors, independent of names and quantization metadata."""

from collections import Counter, defaultdict
from math import prod
from struct import pack

import numpy as np

from . import channels
from .sketch import hash64

BITS = 256
WORDS = BITS // 64
STRIDE = 1 + 2 * WORDS
LIMIT = 192
MIN_ELEMENTS = 4096
WIDTHS = {"layer": WORDS, "channel": channels.BITS // 64, "coarse": 1}
# Stable, local probes. Reuse their coordinates for every layer of a given
# shape, including its transposed representation. No global RNG state.
PROBES = np.random.Generator(np.random.PCG64(72601)).integers(0, 1 << 32, (4, BITS), dtype=np.int64)


def signature(matrix):
    # Positive per-channel scales and zero points preserve order *within*
    # each channel. Keep both axes so the quantizer layout need not be known.
    rows, columns = matrix.shape
    i = PROBES[0] % rows
    j = PROBES[1] % columns
    k = (j + 1 + PROBES[2] % (columns - 1)) % columns
    left, right = matrix[i, j], matrix[i, k]
    if not np.isfinite(left).all() or not np.isfinite(right).all() or (left == right).sum() > BITS * 3 // 8:
        return 0
    order = left > right
    # Recheck the same column pairs in unrelated rows. A common per-column
    # zero point or coordinate ramp can otherwise dominate the wrong axis.
    other = (i + 1 + PROBES[3] % (rows - 1)) % rows
    repeated = (order == (matrix[other, j] > matrix[other, k])).sum()
    if not BITS // 4 <= repeated <= BITS * 3 // 4:
        return 0
    bits = int.from_bytes(np.packbits(order), "little")
    if not BITS // 4 <= bits.bit_count() <= 3 * BITS // 4 or np.unique(left).size < 8:
        return 0
    return bits


def matrix_view(shape, values):
    """Normalize common convolution layouts without guessing arbitrary permutations."""
    if len(shape) == 4 and values.size <= channels.MAX_MATRIX:
        a, b, c, d = shape
        if a == b <= 7 and min(c, d) >= 8:  # HWIO to OIHW
            return values.reshape(shape).transpose(3, 2, 0, 1).reshape(d, -1)
        if b == c <= 7 and min(a, d) >= 8:  # OHWI to OIHW
            return values.reshape(shape).transpose(0, 3, 1, 2).reshape(a, -1)
    axes = [n for n in shape if n != 1]
    if len(axes) == 2:
        return values.reshape(axes)
    return values.reshape(shape[0], -1)


def add(layers, shape, values, unordered=None, reduced=None):
    if values.size < MIN_ELEMENTS or len(shape) < 2:
        return
    matrix = matrix_view(shape, values)
    if min(matrix.shape) < 8:
        return
    if unordered is not None:
        channels.add(unordered, reduced, matrix)
        for items in (unordered, reduced):
            if len(items) >= 2 * channels.LIMIT:
                keep_channels = largest(items)[: channels.LIMIT]
                items.clear()
                items.update(keep_channels)
    rows, cols = matrix.shape
    a, b = signature(matrix), signature(matrix.T)
    if a or b:
        layers.add((rows, cols, a, b))
        if len(layers) >= 2 * LIMIT:
            keep = largest(layers)
            layers.clear()
            layers.update(keep)


def largest(layers):
    return sorted(layers, key=lambda x: (-(x[0] * x[1]), x))[:LIMIT]


def encode(layers, words=WORDS):
    result = []
    for rows, cols, a, b in largest(layers):
        result.append((rows << 32) | cols)
        for value in (a, b):
            result.extend((value >> (64 * i)) & 0xFFFFFFFFFFFFFFFF for i in range(words))
    return result


def pack_models(groups, kind):
    # Reserve a fair share for each model, then let larger models use free slots.
    limit = LIMIT if kind == "layer" else channels.LIMIT
    words = WIDTHS[kind]
    groups = sorted({tuple(g) for g in groups})
    slots = [0] * len(groups)
    remaining = limit
    # Water filling gives short components their full allocation first.
    for rank, i in enumerate(sorted(range(len(groups)), key=lambda j: len(groups[j]))):
        slots[i] = min(len(groups[i]), remaining // (len(groups) - rank))
        remaining -= slots[i]
    values = []
    for group, n in zip(groups, slots, strict=True):
        values.extend(encode(group[:n], words))
    return values, [n for n in slots if n] if len(groups) > 1 else []


def orientations(data, words=WORDS):
    stride = 1 + 2 * words
    if len(data) % stride or len(data) > LIMIT * stride:
        raise ValueError("Invalid layer sketch")
    for start in range(0, len(data), stride):
        rows, cols = divmod(data[start], 1 << 32)
        if not rows or not cols:
            raise ValueError("Empty layer")
        for offset, shape in ((1, (rows, cols)), (1 + words, (cols, rows))):
            bits = sum(data[start + offset + i] << (i * 64) for i in range(words))
            if bits:
                yield start // stride, shape, bits


def anchors(data, kind="layer", sizes=()):
    # Projection hits nominate a pair only. Verification uses the full sketch.
    step, mask = (16, 0xFFFF) if kind == "channel" else (32, 0xFFFFF)
    width = WIDTHS[kind]
    keys = defaultdict(set)
    if sizes and (any(n <= 0 for n in sizes) or sum(sizes) * (1 + 2 * width) != len(data)):
        raise ValueError("Invalid matrix group sizes")
    group = [k for k, n in enumerate(sizes) for _ in range(n)]
    for index, (rows, cols), bits in orientations(data, width):
        target = keys[group[index] if group else 0]
        if kind == "coarse":
            target.add(hash64(pack("<IIQ", rows, cols, bits)))
        else:
            for i in range(8):
                word = (bits >> (i * step)) & mask
                target.add(hash64(pack("<IIII", rows, cols, i, word)))
    # Reserve projections for small models even if a sibling has many more layers.
    cap = {"layer": 64, "channel": 48, "coarse": 24}[kind]
    if len(keys) > 1:
        cap = min(128, max(cap, len(keys) * 16))
    chosen = set()
    for num, values in enumerate(sorted(keys.values(), key=len)):
        quota = (cap - len(chosen)) // (len(keys) - num)
        chosen.update(sorted(values - chosen)[:quota])
    return sorted(chosen)


def _measure(left, right, edges, bits):
    used, taken = set(), set()
    mass = correct = 0
    for (i, j), distance in sorted(edges.items(), key=lambda e: (e[1], e[0])):
        if i in used or j in taken:
            continue
        used.add(i)
        taken.add(j)
        size = prod(left[i])
        mass += size
        correct += size * (bits - distance)
    shapes = [Counter(group.values()) for group in (left, right)]
    total = min(sum(prod(s) * n for s, n in group.items()) for group in shapes)
    comparable = sum(prod(s) * n for s, n in (shapes[0] & shapes[1]).items())
    count = min(len(left), len(right))
    if bits <= channels.BITS:
        # A single histogram, common table or repeated constant is weak evidence.
        supported = mass >= 32768 and len(used) >= 3
    else:
        supported = mass >= 16384 and (len(used) >= 2 or (count == 1 and correct >= mass * bits * 0.94))
    return {
        "hits": len(used),
        "samples": count,
        "matched": mass,
        "total": total,
        "comparable": comparable,
        "score": correct / (total * bits) if supported else 0.0,
    }


def _groups(data, sizes, stride):
    matrices = {i: tuple(sorted(divmod(v, 1 << 32))) for i, v in enumerate(data[::stride])}
    if not sizes:
        return matrices, []
    if any(n <= 0 for n in sizes) or sum(sizes) != len(matrices):
        raise ValueError("Invalid matrix group sizes")
    return matrices, [k for k, n in enumerate(sizes) for _ in range(n)]


def compare(a, b, sizes_a=(), sizes_b=(), *, kind="layer"):
    if not a or not b:
        return {}
    words = WIDTHS[kind]
    bits = words * 64
    stride = 1 + words * 2
    # Deterministic ordering also makes greedy one-to-one assignment symmetric.
    (a, sizes_a), (b, sizes_b) = sorted(((a, sizes_a), (b, sizes_b)), key=lambda x: (len(x[0]), x[0], tuple(x[1])))
    peers = defaultdict(list)
    for j, shape, vector in orientations(b, words):
        peers[(shape, vector) if kind == "coarse" else shape].append((j, vector))
    edges = {}
    threshold = {"layer": BITS // 8, "channel": 24, "coarse": 0}[kind]
    for i, shape, vector in orientations(a, words):
        key = (shape, vector) if kind == "coarse" else shape
        for j, other in peers.get(key, ()):
            distance = (vector ^ other).bit_count()
            if distance <= threshold:
                edges[i, j] = min(distance, edges.get((i, j), bits))
    left, lg = _groups(a, sizes_a, stride)
    right, rg = _groups(b, sizes_b, stride)
    best = _measure(left, right, edges, bits)
    if lg or rg:
        # Partition only actual matches, rather than comparing every possible pair again.
        groups = defaultdict(dict)
        for (i, j), d in edges.items():
            groups[lg[i] if lg else 0, rg[j] if rg else 0][i, j] = d
        for (u, v), matches in groups.items():
            if len(matches) < 3:
                continue
            x = {i: s for i, s in left.items() if not lg or lg[i] == u}
            y = {j: s for j, s in right.items() if not rg or rg[j] == v}
            detail = _measure(x, y, matches, bits)
            if detail["hits"] >= 3 and detail["matched"] >= 32768 and detail["score"] > max(0.8, best["score"]):
                best = {**detail, "component": True}
    return best
