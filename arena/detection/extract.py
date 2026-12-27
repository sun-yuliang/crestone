"""Read regular members in memory. Never unpack, import, link or launch submitted files."""

import re
import struct
import zlib
from pathlib import PurePosixPath

from elftools.common.exceptions import ELFError
from pefile import PEFormatError

from worker.unpack import MAX_BYTES, MAX_ENTRIES, entries

from .code import Code
from .native import RUNTIME
from .weights import MAX_MODEL, Weights

PART = re.compile(r"^(.+?)(?:[._-]part[._-]?|[._-])([0-9]{1,5})(\.(?:bin|onnx|weights|gz|lz4))?$", re.IGNORECASE)


def members(source):
    for item, file in entries(source):
        if item.size > MAX_MODEL:
            raise ValueError("Model budget exceeded")
        if file is not None:
            yield item.name, file.read()


def joined(files):
    parts = {}
    pending = total = 0
    for count, (name, data) in enumerate(files, 1):
        total += len(data)
        if count > MAX_ENTRIES or total > MAX_BYTES or len(data) > MAX_MODEL:
            raise ValueError("Input budget exceeded")
        match = PART.fullmatch(name)
        if match and not data.startswith((b"\x7fELF", b"MZ")):
            prefix, n, suffix = match.groups()
            pending += len(data)
            if pending > MAX_MODEL:
                raise ValueError("Split model budget exceeded")
            parts.setdefault(prefix + (suffix or ""), []).append((int(n), data))
        else:
            yield name, data
    for name, group in parts.items():
        group.sort(key=lambda x: x[0])
        yield name, b"".join(part for _, part in group)


def extract(files):
    code, weights = Code(), Weights()
    failures = set()
    for name, data in joined(files):
        path = PurePosixPath(name.lower())
        if not data:
            continue
        native = data.startswith((b"\x7fELF", b"MZ"))
        if not native and RUNTIME.match(path.name):
            continue
        if native:
            unit = Code()
            try:
                unit.native(data)
            except (ELFError, PEFormatError, ValueError, IndexError, struct.error):
                failures.add("code")
            else:
                code.include(unit)
                if not unit.parts and RUNTIME.match(path.name):
                    continue
        elif (
            data.startswith(b"#!")
            or path.suffix in {".py", ".lua", ".js", ".sh"}
            or path.name == "pbrain"
            and b"\0" not in data[:4096]
        ):
            if len(data) > 4 << 20:
                raise ValueError("Script budget exceeded")
            code.script(data)
        try:
            weights.inspect(data, path.name, native=native)
        except (ValueError, TypeError, RuntimeError, zlib.error, struct.error):
            failures.add("weights")
    result = {"code": code.finish(), "weights": weights.finish()}
    if failures and not any(result.values()):
        raise ValueError("Static analysis failed")
    if failures:
        result["failures"] = sorted(failures)
    return result
