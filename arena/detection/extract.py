"""Read regular members in memory. Never unpack, import, link or launch submitted files."""

import re
import struct
import zlib
from pathlib import PurePosixPath

from elftools.common.exceptions import ELFError
from pefile import PEFormatError

from worker.unpack import MAX_BYTES, MAX_ENTRIES, entries

from .code import MAX_TEXT, Code
from .native import RUNTIME
from .source import SUFFIXES
from .stream import GzipInput
from .weights import GZIP, MAX_MODEL, Weights

PART = re.compile(r"^(.+?)(?:[._-]part[._-]?|[._-])([0-9]{1,5})(\.(?:bin|onnx|weights|gz|lz4))?$", re.IGNORECASE)


def read_input(name, file, size):
    if size > MAX_MODEL:
        raise ValueError("Model budget exceeded")
    if size >= 4 << 20 and not PART.fullmatch(name):
        prefix = file.read(3)
        if prefix == GZIP:
            return GzipInput(prefix, file, size)
        # Streaming tar members cannot seek backwards. Read the tail into one buffer.
        data = bytearray(size)
        data[:3] = prefix
        for pos in range(3, size, 1 << 20):
            n = min(1 << 20, size - pos)
            block = file.read(n)
            if len(block) != n:
                raise ValueError("Truncated member")
            data[pos : pos + n] = block
        return data
    return file.read()


def members(source):
    for item, file in entries(source):
        if file is not None:
            yield item.name, read_input(item.name, file, item.size)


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
    code, libraries, weights = Code(), Code(), Weights()
    skipped = library_count = 0
    failures = set()
    for name, data in joined(files):
        path = PurePosixPath(name.lower())
        if not data:
            continue
        if isinstance(data, GzipInput):
            try:
                weights.stream(data, path.name)
            except (KeyError, AttributeError, ValueError, TypeError, RuntimeError, zlib.error, struct.error):
                failures.add("weights")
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
                if not unit.parts:
                    skipped += 1
                    continue
                if unit.library:
                    library_count += 1
                    libraries.include(unit)
                else:
                    code.include(unit)
        elif (
            data.startswith(b"#!") or path.suffix in SUFFIXES or path.name == "pbrain" and b"\0" not in data[:4096]
        ):
            if len(data) > 4 << 20:
                raise ValueError("Script budget exceeded")
            code.script(data, path.suffix)
        if code.size + libraries.size > MAX_TEXT:
            raise OverflowError("Combined code budget exceeded")
        try:
            weights.inspect(data, path.name, native=native)
        except (KeyError, AttributeError, ValueError, TypeError, RuntimeError, zlib.error, struct.error):
            failures.add("weights")
    # A shared runtime must not turn two different executable entry points
    # into a whole-program match. Retain a library only for library-only engines.
    program = code.finish()
    if not program:
        program = libraries.finish()
    else:
        skipped += library_count
    if program and skipped:
        program["omitted_libraries"] = skipped
    result = {"code": program, "weights": weights.finish()}
    if failures and not any(result.values()):
        raise ValueError("Static analysis failed")
    if failures:
        result["failures"] = sorted(failures)
    return result
