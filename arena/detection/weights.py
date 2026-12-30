"""Model-level exact hits, byte anchors and precision-independent numerical evidence."""

import re
import struct
import zlib
from collections import defaultdict
from hashlib import sha256

import lz4.frame
import numpy as np

from . import tensors
from .sketch import chunk_hashes, hash64, overlap, retain, sample
from .stream import kata_stream

GZIP = b"\x1f\x8b\x08"
LZ4 = b"\x04\x22\x4d\x18"
EMBEDDED = re.compile(rb"\x1f\x8b\x08|\x04\x22\x4d\x18|\x6a\xcc\xd8\xac|\x08[\x03-\x12]\x12.\w{3,24}\x1a")
MIN_WINDOWS = 64
NUMBERS = 2048
WINDOW = 128
MAX_MODEL = 384 << 20
MAX_EXPANDED = 768 << 20


def unzip(data, budget):
    """One frame only, also for a stream surrounded by arbitrary binary data."""
    gzip = data[:3] == GZIP
    reader = zlib.decompressobj(31) if gzip else lz4.frame.LZ4FrameDecompressor()
    result = bytearray()
    for pos in range(0, len(data), 1 << 18):
        block = reader.decompress(data[pos : pos + (1 << 18)], max_length=budget - len(result) + 1)
        if len(result) + len(block) > budget:
            raise OverflowError("Expansion limit exceeded")
        result.extend(block)
        if reader.eof:
            return result
    raise ValueError("Truncated frame")


def priority(sign):
    # Order by a subset of bits to preserve most samples after small changes.
    return ((sign * 40503) & 65535, sign)


def compact(entries):
    if len(entries) <= NUMBERS:
        return entries
    # Partition on the same low-bit priority used by numerical matching.
    values = np.fromiter(entries, dtype=np.uint64)
    ranks = (values * 40503) & 65535
    limit = np.partition(ranks, NUMBERS - 1)[NUMBERS - 1]
    selected = values[ranks < limit].tolist()
    selected.extend(sorted(values[ranks == limit].tolist())[: NUMBERS - len(selected)])
    return selected


def numerical(windows, target):
    with np.errstate(all="ignore"):
        step = WINDOW * 4096
        for offset in range(0, windows.size, step):
            block = windows[offset : offset + step + WINDOW - 1].astype(np.float32)
            if len(block) < WINDOW:
                continue
            # A seven-bit local rank pattern selects about 1/128 of the
            # offsets. It survives FP conversion and ignores tensor boundaries.
            ranks = block[8:] > block[:-8]
            packed = np.ndarray((len(block) - WINDOW + 1,), "<u8", buffer=ranks, strides=(1,))
            positions = np.flatnonzero((packed & 0x00FFFFFFFFFFFFFF) == 0x0001000001010001)
            if len(positions) > 8192:
                positions = positions[:: (len(positions) + 8191) // 8192]
            batch = np.lib.stride_tricks.sliding_window_view(block, WINDOW)[positions]
            a, b = batch[:, :64], batch[:, 64:]
            bits = a > b
            ones = bits.sum(axis=1)
            valid = (ones >= 12) & (ones <= 52) & ((a != b).sum(axis=1) > 32) & np.isfinite(batch).all(axis=1)
            values = np.packbits(bits[valid], axis=1).view("<u8").ravel()
            target.update(values.tolist())
            if len(target) > NUMBERS * 3:
                keep = compact(target)
                target.clear()
                target.update(keep)


def float_spans(blob):
    """Find page-aligned runs of headerless floating-point tables in binaries."""
    for dtype in ("<f4", "<f2"):
        page = 4096
        stride = page // np.dtype(dtype).itemsize
        count = len(blob) // page
        if count < 4:
            continue
        arr = np.frombuffer(blob, dtype, count=count * stride).reshape(count, stride)
        with np.errstate(all="ignore"):
            probe = np.abs(arr[:, ::32].astype(np.float32))
            valid = (probe < 1e3).all(axis=1) & (((probe > 1e-7) & (probe < 8)).mean(axis=1) > 0.8)
        edges = np.flatnonzero(np.diff(valid, prepend=False, append=False)).reshape(-1, 2)
        for start, end in edges:
            if end - start >= 4 and tensors.plausible(arr[start]):
                yield start * page, end * page


class Weights:
    def __init__(self):
        self.numbers, self.chunks, self.shapes = set(), set(), set()
        self.digests, self.formats = set(), set()
        self.expanded = self.frames = self.models = 0

    def stream(self, source, name):
        self.frames += 1
        if self.frames > 128:
            raise ValueError("Too many frames")
        hasher = sha256()

        def chunks():
            for block in source.blocks(min(MAX_EXPANDED - self.expanded, MAX_MODEL)):
                self.expanded += len(block)
                hasher.update(block)
                yield block

        stream = chunks()
        prefix = bytearray()
        for block in stream:
            prefix.extend(block)
            if len(prefix) >= 8192:
                break
        if b"@BIN@" in prefix[:8192]:
            self.collect("KataGomo", kata_stream(prefix, stream), None, hasher)
        else:
            for block in stream:
                prefix.extend(block)
            self.model(prefix, name)

    def inspect(self, data, name, *, native=False, raw_tables=True):
        if not native:
            if data.startswith((LZ4, GZIP)):
                data = self.inflate(memoryview(data))
            if self.model(data, name):
                return
        # Ignore spurious magic bytes in code, accept only independently
        # validated frames or known model headers. Never load the surrounding object.
        for marker in EMBEDDED.finditer(data):
            if self.frames >= 128:
                raise ValueError("Too many embedded frames")
            pos = marker.start()
            view = memoryview(data)[pos:]
            if view[:3] == GZIP or view[:4] == LZ4:
                try:
                    expanded = self.inflate(view)
                except (ValueError, zlib.error, RuntimeError):
                    continue
                self.model(expanded, "")
            elif view[:4] == tensors.RAPFI:
                if len(view) < 20:
                    continue
                _, arch, _, _, desc = struct.unpack_from("<5I", view)
                if arch == tensors.MIX9 and desc <= 1 << 20 and len(view) >= 20 + desc + tensors.MIX9_SIZE:
                    self.model(bytes(view[: 20 + desc + tensors.MIX9_SIZE]), "")
            else:
                try:
                    self.model(view, "", embedded_onnx=True)
                except (ValueError, TypeError):
                    continue
        if native and raw_tables:
            for start, end in float_spans(data):
                self.model(data[start:end], "", embedded_raw=True)

    def inflate(self, data):
        self.frames += 1
        decoded = unzip(data, min(MAX_EXPANDED - self.expanded, MAX_MODEL))
        self.expanded += len(decoded)
        return decoded

    def model(self, data, name, *, embedded_onnx=False, embedded_raw=False):
        if len(data) < MIN_WINDOWS * WINDOW:
            return False
        if embedded_onnx:
            fmt, arrays = "ONNX", tensors.onnx(data)
        elif data.startswith(tensors.RAPFI):
            fmt, arrays = "Rapfi", tensors.rapfi(data)
        elif b"@BIN@" in data[:8192] and data.count(b"@BIN@") >= 2:
            fmt, arrays = "KataGomo", tensors.kata(data)
        elif data[0] == 8 and (data[2] == 18 or name.endswith(".onnx")):
            fmt, arrays = "ONNX", tensors.onnx(data)
        elif data.startswith(b'{\n  "architecture":'):
            fmt, arrays = "AlphaGomoku", tensors.indexed(data, alpha=True)
        elif name.endswith(".safetensors") or (
            data[8:10] == b'{"' and 0 < int.from_bytes(data[:8], "little") <= 1 << 20
        ):
            fmt, arrays = "Safetensors", tensors.indexed(data)
        elif dtype := tensors.raw_type(data):
            fmt = "FP32" if dtype == "<f4" else "FP16"
            n = len(data) // np.dtype(dtype).itemsize
            arrays = [((n,), np.frombuffer(data, dtype, n))]
        elif name.endswith((".bin", ".nnue", ".int8", ".weights")) and len(set(data[:8192])) >= 64:
            fmt, arrays = "Raw", [((len(data),), np.frombuffer(data, "i1"))]
        else:
            return False

        digest = None if embedded_onnx or embedded_raw else sha256(data)
        self.collect(fmt, arrays, data, digest)
        return True

    def collect(self, fmt, arrays, data, digest):
        shapes, signs, blocks = set(), set(), set()
        tensor_hash = sha256(b"ONNX weights") if fmt == "ONNX" else None
        for shape, values in arrays:
            if tensor_hash:
                tensor_hash.update(str((shape, values.dtype.str)).encode())
                tensor_hash.update(values)
            if values.size >= WINDOW:
                if fmt in ("ONNX", "KataGomo", "AlphaGomoku", "Safetensors"):
                    chunk_hashes(memoryview(values).cast("B"), 10, blocks)
                shapes.add(hash64(str(shape).encode()))
                numerical(values, signs)
        if len(signs) < MIN_WINDOWS:
            return
        if fmt in ("ONNX", "KataGomo", "AlphaGomoku", "Safetensors"):
            self.chunks.update(blocks)
            retain(self.chunks)
        else:
            chunk_hashes(data, 10, self.chunks)
        if tensor_hash:
            self.digests.add(tensor_hash.hexdigest())
        if digest is not None:
            self.models += 1
            self.digests.add(digest.hexdigest())
        self.formats.add(fmt)
        self.shapes.update(shapes)
        self.numbers.update(signs)
        self.numbers = set(compact(self.numbers))
        retain(self.shapes, 512)
        if len(self.digests) > 128:
            raise ValueError("Too many models")

    def finish(self):
        if len(self.numbers) < MIN_WINDOWS:
            return {}
        return {
            "digests": sorted(self.digests),
            "formats": sorted(self.formats),
            "models": self.models,
            "shape": sample(self.shapes),
            "number": sorted(self.numbers, key=priority),
            "chunk": sample(self.chunks),
        }


def near_windows(a, b):
    # Four disjoint bands generate possible neighbours. Verify all 64 bits
    # and count a window at most once on each side.
    cutoff = min(priority(v[-1]) if len(v) == NUMBERS else (65536, 0) for v in (a, b))
    # Break equal-length ties deterministically: greedy matching depends on traversal order.
    left, right = sorted(([x for x in v if priority(x) <= cutoff] for v in (a, b)), key=lambda v: (len(v), v))
    buckets = defaultdict(list)
    for x in right:
        for shift in range(0, 64, 16):
            key = shift, (x >> shift) & 65535
            if len(buckets[key]) < 64:
                buckets[key].append(x)
    used = set(left) & set(right)
    for x in left:
        if x in used:
            continue
        for shift in range(0, 64, 16):
            match = next(
                (
                    k
                    for k in buckets.get((shift, (x >> shift) & 65535), ())
                    if k not in used and (k ^ x).bit_count() <= 5
                ),
                None,
            )
            if match is not None:
                used.add(match)
                break
    return len(used), len(left)


def compare_weights(a, b):
    if not a or not b:
        return None, {}
    if set(a["digests"]) & set(b["digests"]):
        return 1.0, {"exact": True}
    raw = overlap(a["chunk"], b["chunk"])
    shapes = overlap(a["shape"], b["shape"])
    hits, n = near_windows(a["number"], b["number"])
    # Tiny intersections can occur after aligning sketches from very different
    # model sizes. Avoid extrapolating them to the entire model.
    if n < 64 and raw["samples"] < 32:
        return None, {}
    numeric = hits / n if n >= 64 else 0
    coverage = raw["contain"] if raw["samples"] >= 32 else 0
    # A shared constant table is not sufficient when the available numerical
    # windows contradict a block match.
    if coverage > 0.5 and n >= 64 and numeric < 0.1:
        return None, {"conflicting": True}
    return min(0.999, max(coverage, numeric)), {
        "hits": hits,
        "samples": n,
        "chunk": raw,
        "shape": shapes,
        "basis": "numeric" if numeric >= coverage else "chunk",
    }
