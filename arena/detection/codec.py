"""Store sorted 64-bit sketches without decimal strings or executable serialization."""

import json
from struct import pack, unpack_from


def encode(features):
    header, chunks = {}, []
    for name, component in (features or {}).items():
        if name not in ("code", "weights"):
            header[name] = component
            continue
        values = {}
        for key, value in component.items():
            if isinstance(value, list) and value and isinstance(value[0], int):
                chunks.append(pack(f"<{len(value)}Q", *value))
                values[key] = {"count": len(value)}
            else:
                values[key] = value
        header[name] = values
    meta = json.dumps(header, separators=(",", ":")).encode()
    return b"".join([pack("<I", len(meta)), meta, *chunks])


def decode(blob):
    (size,) = unpack_from("<I", blob)
    offset = 4 + size
    result = json.loads(bytes(blob[4:offset]))
    for name, values in result.items():
        if name in ("code", "weights"):
            for key, value in values.items():
                if isinstance(value, dict):
                    count = value["count"]
                    if not 0 < count <= 4096:
                        raise ValueError("Invalid sketch size")
                    values[key] = list(unpack_from(f"<{count}Q", blob, offset))
                    offset += 8 * count
    if offset != len(blob):
        raise ValueError("Invalid profile length")
    return result
