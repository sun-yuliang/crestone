"""Permutation-tolerant sketches of channel distributions. No layer names or model execution."""

import numpy as np

from .sketch import hash64

BITS = 128
LIMIT = 128
MAX_MATRIX = 1 << 20
# Fixed projections of three standardized channel statistics. Use the odd
# part of the empirical characteristic function to reduce agreement from
# similar distribution widths alone. Never use the shape as a positive hit.
_directions = np.random.Generator(np.random.PCG64(923)).normal(size=(3, BITS))
_directions /= np.linalg.norm(_directions, axis=0)
_directions *= np.random.Generator(np.random.PCG64(641)).uniform(3.5, 6.75, BITS)
DIRECTIONS = _directions.astype(np.float32)


def signature(matrix):
    # Centering and normalizing each channel removes its scale and zero point.
    # Row statistics ignore column order. Summing their projections ignores row order.
    if not 32 <= matrix.shape[0] <= 4096 or matrix.shape[1] < 16:
        return 0
    with np.errstate(all="ignore"):
        delta = matrix - matrix.mean(axis=1, keepdims=True)
        rms = np.sqrt(np.einsum("ij,ij->i", delta, delta) / matrix.shape[1])
        valid = (rms > 0) & np.isfinite(rms)
        if valid.sum() < max(32, matrix.shape[0] * 0.8):
            return 0
        high, low = delta.max(axis=1), delta.min(axis=1)
        np.abs(delta, out=delta)
        stats = np.stack((high, low, delta.mean(axis=1)), axis=1)[valid] / rms[valid, None]
        spread = stats.std(axis=0)
        if not np.isfinite(spread).all() or spread.min() < 1e-5 or np.unique(stats[:, 0]).size < 16:
            return 0
        stats -= stats.mean(axis=0)
        stats /= spread
        waves = stats @ DIRECTIONS
        np.sin(waves, out=waves)
        sums = waves.sum(axis=0)
    if not np.isfinite(sums).all() or np.median(np.abs(sums)) < 0.05 * np.sqrt(len(stats)):
        return 0
    return int.from_bytes(np.packbits(sums > 0), "little")


def coarse(matrix):
    """Invariant row summaries under symmetric absmax quantization to [-7, 7]."""
    if min(matrix.shape) < 32 or not np.isfinite(matrix).all():
        return 0
    bound = np.maximum(matrix.max(axis=1), -matrix.min(axis=1))
    # A channel many orders of magnitude below the strongest one can
    # disappear entirely after quantization with a minimum scale.
    live = bound > bound.max() * 1e-6
    if np.count_nonzero(live) < 32:
        return 0
    bound[~live] = 1
    with np.errstate(under="ignore"):
        codes = matrix / bound[:, None]
        np.rint(codes * 7, out=codes)
    # A changed channel can move anywhere. Preserve its signed first and
    # second moments together, then compare the complete multiset.
    sums = codes.sum(axis=1, dtype=np.int64).astype(np.uint64)
    squares = np.einsum("ij,ij->i", codes, codes).astype(np.uint64)
    keys = ((sums << 32) | squares)[live]
    keys.sort()
    if (keys[1:] != keys[:-1]).sum() < 16:
        return 0
    return hash64(keys.astype("<u8", copy=False))


def add(target, reduced, matrix):
    if matrix.size > MAX_MATRIX or min(matrix.shape) < 16 or max(matrix.shape) < 32:
        return
    matrix = matrix.astype(np.float32, copy=False)
    a, b = signature(matrix), signature(matrix.T)
    if a or b:
        target.add((*matrix.shape, a, b))
    low, high = coarse(matrix), coarse(matrix.T)
    if low or high:
        reduced.add((*matrix.shape, low, high))
