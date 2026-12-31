"""Bounded TensorProto reader. Never resolve external data or construct an inference session."""

import math
import re

import numpy as np

# TensorProto.data_type -> (raw dtype, typed field). The two 16-bit float
# formats use int32_data for the bit pattern, not the numeric value.
TYPES = {
    1: ("<f4", 4),
    2: ("u1", 5),
    3: ("i1", 5),
    4: ("<u2", 5),
    5: ("<i2", 5),
    6: ("<i4", 5),
    7: ("<i8", 7),
    9: ("?", 5),
    10: ("<f2", 5),
    11: ("<f8", 10),
    12: ("<u4", 11),
    13: ("<u8", 11),
    16: ("<u2", 5),
    21: ("u1", 5),
    22: ("u1", 5),
}
MAX_ELEMENTS = 32 << 20  # Limit allocations for variable-length or expanding representations.


def varint(data, pos):
    value = 0
    for shift in range(0, 64, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError("Bad varint")


def fields(data):
    pos = 0
    for _ in range(200_000):
        if pos == len(data):
            return
        key, pos = varint(data, pos)
        field, wire = divmod(key, 8)
        if not 0 < field < 1 << 29 or wire not in (0, 1, 2, 5):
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
        yield field, wire, value
    raise ValueError("Too many fields")


def integers(blocks):
    for block in blocks:
        if isinstance(block, int):
            yield block
        else:
            pos = 0
            while pos < len(block):
                number, pos = varint(block, pos)
                yield number


def typed_integers(blocks, kind, dtype, count):
    storage = np.dtype("<u2") if kind in (10, 16) else dtype
    if count > MAX_ELEMENTS or count > sum(1 if isinstance(b, int) else len(b) for b in blocks):
        raise ValueError("Invalid integer tensor size")
    low, high = (0, 1) if kind == 9 else (np.iinfo(storage).min, np.iinfo(storage).max)

    def values():
        for value in integers(blocks):
            if low < 0 and value >= 1 << 63:
                value -= 1 << 64
            if not low <= value <= high:
                raise ValueError("Out-of-range typed tensor")
            yield value

    stream = values()
    result = np.fromiter(stream, dtype=storage, count=count)
    if next(stream, None) is not None:
        raise ValueError("Excess integer data")
    return result.view(dtype)


def bfloat(values):
    if values.size > MAX_ELEMENTS:
        raise ValueError("BFloat16 expansion budget exceeded")
    return (values.astype("<u4") << 16).view("<f4")


def unpack_nibbles(packed, count, signed):
    if count > MAX_ELEMENTS:
        raise ValueError("4-bit expansion budget exceeded")
    values = np.empty(2 * packed.size, dtype="u1")
    np.bitwise_and(packed, 15, out=values[::2])
    np.right_shift(packed, 4, out=values[1::2])
    if signed:
        values ^= 8
        values -= 8
        values = values.view("i1")
    return values[:count]


def initializer(tensor):
    dims, data = [], []
    kind = field = None
    for key, wire, value in fields(tensor):
        if key == 1 and wire in (0, 2):
            for dim in integers([value]):
                if len(dims) >= 32 or dim > 1 << 32:
                    raise ValueError("Invalid ONNX dimension")
                dims.append(dim)
        elif key == 2 and wire == 0 and kind is None:
            kind = value
        elif key == 13 or (key == 14 and (wire != 0 or value != 0)):
            raise ValueError("External tensor data")
        elif key in (4, 5, 7, 9, 10, 11):
            if field is not None and (field != key or key == 9):
                raise ValueError("Ambiguous tensor data")
            if wire != 2 and (key == 9 or wire != {4: 5, 10: 1}.get(key, 0)):
                raise ValueError("Invalid tensor encoding")
            field = key
            data.append(value)
        elif key in (1, 2, 3, 6):
            raise ValueError("Unsupported ONNX initializer")
    if kind not in TYPES:
        raise ValueError("Unsupported tensor type")
    code, typed = TYPES[kind]
    dtype = np.dtype(code)
    size = math.prod(dims)
    if field is None and size == 0:
        return tuple(dims), np.empty(0, dtype=dtype)
    if field not in (9, typed):
        raise ValueError("Unsupported or incomplete ONNX initializer")
    count = (size + 1) // 2 if kind in (21, 22) else size
    if field in (5, 7, 11):
        values = typed_integers(data, kind, dtype, count)
    else:
        if sum(map(len, data)) != count * dtype.itemsize or any(len(b) % dtype.itemsize for b in data):
            raise ValueError("Invalid tensor size")
        values = np.frombuffer(data[0] if len(data) == 1 else b"".join(data), dtype=dtype)
    if kind in (21, 22):
        values = unpack_nibbles(values, size, kind == 22)
    elif kind == 16:
        values = bfloat(values)
    return tuple(dims), values


def constant(node):
    # Some exporters store weights as Constant.value rather than initializers.
    attributes = []
    op = None
    for k, wire, value in fields(node):
        if k == 4:
            op = value
            if op != b"Constant":
                return
        elif k == 5 and wire == 2:
            attributes.append(value)
    if op == b"Constant":
        for attribute in attributes:
            for key, wire, value in fields(attribute):
                if key == 5 and wire == 2:
                    yield initializer(value)


def onnx(blob, *, include_constants=True):
    # Embedded models can have trailing bytes from their host program. Only
    # the length-delimited graph is needed, including all its initializers.
    graph = next((v for k, wire, v in fields(memoryview(blob)) if k == 7 and wire == 2), None)
    if graph is None:
        raise ValueError("Missing graph")
    for key, wire, value in fields(graph):
        if include_constants and key == 1 and wire == 2:
            yield from constant(value)
        if key == 15:
            raise ValueError("Unsupported sparse initializer")
        if key == 5:
            if wire != 2:
                raise ValueError("Invalid initializer")
            yield initializer(value)


def _block_spec(node):
    inputs, attributes = [], {}
    op = domain = None
    for key, wire, value in fields(node):
        if wire != 2:
            continue
        if key == 1:
            if len(inputs) < 4:
                if len(value) > 4096:
                    raise ValueError("Oversized input name")
                inputs.append(bytes(value))
            elif value:
                return None
        elif key == 4:
            op = value
        elif key == 7:
            domain = value
        elif key == 5:
            name = number = None
            for k, w, v in fields(value):
                if k == 1 and w == 2 and len(v) <= 32:
                    name = bytes(v)
                elif k == 3 and w == 0:
                    number = v
            if name is not None and number is not None:
                attributes[name] = number
    if op == b"MatMulNBits" and domain == b"com.microsoft" and len(inputs) >= 3:
        return inputs[1:], attributes
    return None


def block_matrices(data):
    """Additional views of inline ONNX Runtime low-bit linear weights. Never evaluate nodes."""
    graph = next(v for k, w, v in fields(memoryview(data)) if k == 7 and w == 2)
    if not re.search(b"MatMulNBits", graph):
        return
    plans = {}
    names = set()
    for key, wire, value in fields(graph):
        if key != 1 or wire != 2 or not re.search(b"MatMulNBits", value):
            continue
        spec = _block_spec(value)
        if not spec:
            continue
        inputs, attributes = spec
        if attributes.get(b"bits", 4) != 4 or not all(k in attributes for k in (b"K", b"N", b"block_size")):
            continue
        if len(plans) >= 1024 or (inputs[0] in plans and plans[inputs[0]] != spec):
            raise ValueError("Ambiguous packed matrix")
        plans[inputs[0]] = spec
        names.update(inputs)
    if not plans:
        return
    tensors = {}
    for key, wire, value in fields(graph):
        if key != 5 or wire != 2:
            continue
        name = next((bytes(v) for k, w, v in fields(value) if k == 8 and w == 2 and len(v) <= 4096), None)
        if name and name in names:
            if name in tensors:
                raise ValueError("Duplicate packed tensor")
            tensors[name] = value
    remaining = MAX_ELEMENTS * 2
    for inputs, attrs in plans.values():
        if any(k and k not in tensors for k in inputs):
            continue  # Dynamic operands have no reliable static representation.
        rows, cols, block = attrs[b"N"], attrs[b"K"], attrs[b"block_size"]
        if not (16 <= block <= 4096 and not block & (block - 1) and rows and cols):
            raise ValueError("Invalid quantization block")
        blocks = (cols + block - 1) // block
        n = rows * blocks
        remaining -= n * block
        if n * block > MAX_ELEMENTS or remaining < 0:
            raise ValueError("Packed matrix budget exceeded")
        shape, raw = initializer(tensors[inputs[0]])
        _, scale = initializer(tensors[inputs[1]])
        if (
            shape != (rows, blocks, block // 2)
            or raw.dtype != np.uint8
            or scale.size != n
            or scale.dtype.kind != "f"
        ):
            raise ValueError("Bad packed matrix layout")
        if not np.isfinite(scale).all() or (scale < 0).any():
            raise ValueError("Bad block scales")
        zeros = 8
        if len(inputs) > 2 and inputs[2]:
            _, zp = initializer(tensors[inputs[2]])
            width = (blocks + 1) // 2
            if zp.dtype == np.uint8 and zp.size == rows * width:
                offsets = unpack_nibbles(zp, zp.size * 2, False)
                zeros = offsets.reshape(rows, width * 2)[:, :blocks, None]
            elif zp.dtype.kind == "f" and zp.size == n and np.isfinite(zp).all():
                zeros = zp.reshape(rows, blocks, 1)
            else:
                raise ValueError("Bad block zero points")
        codes = unpack_nibbles(raw, n * block, False).reshape(rows, blocks, block).astype("f")
        codes -= zeros
        codes *= scale.reshape(rows, blocks, 1)
        yield (rows, cols), codes.reshape(rows, blocks * block)[:, :cols].ravel()
