"""Bounded, data-only numeric arrays. Never follow archive paths or unpickle objects."""

import io
import math
import re
import struct
import zipfile
from contextlib import contextmanager

import numpy as np

from worker.unpack import MAX_ENTRIES

from .tensors import raw_type

NPY = b"\x93NUMPY"
ZIP = b"PK\x03\x04"
STORAGE = re.compile(r"(?:[^/]+/)?data/[0-9]+")
MAX_HEADER = 16 << 10


def array(data):
    """Read only a validated NumPy header, then view its inline numeric buffer."""
    stream = io.BytesIO(data[: MAX_HEADER + 12])
    version = np.lib.format.read_magic(stream)
    if version not in ((1, 0), (2, 0), (3, 0)):
        raise ValueError("Unsupported NPY version")
    reader = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
    shape, fortran, dtype = reader(stream, max_header_size=MAX_HEADER)
    if dtype.hasobject or dtype.kind not in "biuf" or dtype.itemsize not in (1, 2, 4, 8):
        raise ValueError("Unsupported array type")
    if len(shape) > 32 or any(type(n) is not int or not 0 <= n <= len(data) for n in shape):
        raise ValueError("Invalid array shape")
    offset = stream.tell()
    if math.prod(shape) * dtype.itemsize != len(data) - offset:
        raise ValueError("Inconsistent array size")
    values = np.frombuffer(data, dtype, offset=offset)
    if fortran:
        values = values.reshape(shape, order="F").ravel()
    return shape, values.astype(dtype.newbyteorder("<"), copy=False)


@contextmanager
def archive(data, budget):
    # Bound the directory before ZipFile allocates one object per member.
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if end < 0 or end + 22 > len(data):
        raise ValueError("Invalid ZIP directory")
    count, size = struct.unpack_from("<HI", data, end + 10)
    if count > MAX_ENTRIES or size > 2 << 20:
        raise ValueError("Archive directory budget exceeded")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            files = [m for m in z.infolist() if not m.is_dir()]
            if len(z.infolist()) != count or len({m.filename for m in files}) != len(files):
                raise ValueError("Ambiguous archive")
            if any(
                m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or m.flag_bits & 1 for m in files
            ):
                raise ValueError("Unsupported compression")
            total = sum(m.file_size for m in files)
            if total > budget:
                raise ValueError("Archive expansion budget exceeded")
            yield z, files, total
    except (zipfile.BadZipFile, EOFError, NotImplementedError) as exc:
        raise ValueError("Invalid ZIP member") from exc


def member(z, item):
    """Bound decompression calls even when a header disagrees with the stream."""
    buffer = bytearray()
    with z.open(item) as stream:
        while chunk := stream.read(256 << 10):
            if len(buffer) + len(chunk) > item.file_size:
                raise ValueError("Oversized array member")
            buffer.extend(chunk)
    if len(buffer) != item.file_size:
        raise ValueError("Truncated array member")
    return buffer


def storages(z, files):
    # PyTorch stores tensor bytes separately from its executable pickle metadata.
    # Inspect plausible floating point regions only. Do not infer a complete model.
    for item in files:
        if item.file_size >= 8192 and STORAGE.fullmatch(item.filename):
            data = member(z, item)
            dtype = raw_type(data)
            if dtype and len(data) % np.dtype(dtype).itemsize == 0:
                values = np.frombuffer(data, dtype)
                yield values.shape, values
