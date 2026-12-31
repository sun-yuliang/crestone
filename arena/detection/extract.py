"""Read regular members in memory. Never unpack, import, link or launch submitted files."""

import re
import struct
import zlib
from pathlib import PurePosixPath

from elftools.common.exceptions import ELFError
from pefile import PEFormatError

from worker.unpack import MAX_BYTES, MAX_ENTRIES, entries

from .code import MAX_TEXT, Code
from .containers import NPY, ZIP
from .native import RUNTIME
from .source import SUFFIXES
from .stream import GzipInput
from .tensors import RAPFI
from .weights import GZIP, LZ4, MAX_MODEL, Weights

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
            parts.setdefault((prefix, suffix or ""), []).append((int(n), name, data))
        else:
            yield name, data
    for (prefix, suffix), group in parts.items():
        group.sort(key=lambda x: x[0])
        first = group[0][0]
        # Numbered stand-alone models are common. Never fuse distinct containers,
        # duplicated indices or non-contiguous sets into a fictitious full model.
        if (
            len(group) < 2
            or first not in (0, 1)
            or any(n != first + i for i, (n, _, _) in enumerate(group))
            or any(
                data.startswith((GZIP, LZ4, RAPFI, NPY, ZIP))
                or data[8:10] == b'{"'
                and 0 < int.from_bytes(data[:8], "little") <= 1 << 20
                or data[:1] == b"\x08"
                and data[2:3] in (b"\x12", b"\x3a")
                for _, _, data in group[1:]
            )
            or suffix == ".onnx"
            and any(data[:1] == b"\x08" for _, _, data in group[1:])
        ):
            for _, name, data in group:
                yield name, data
            continue
        yield prefix + suffix, b"".join(part for _, _, part in group)


def extract(files):
    code, libraries, weights = Code(), Code(), Weights()
    primary = None
    has_executable = False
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
        raw_tables = True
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
                    raw_tables = False
                    library_count += 1
                    libraries.include(unit)
                else:
                    has_executable = True
                    if PurePosixPath(name).parts == ("pbrain",) and unit.finish():
                        primary = unit
                    code.include(unit)
        elif (
            data.startswith(b"#!") or path.suffix in SUFFIXES or path.name == "pbrain" and b"\0" not in data[:4096]
        ):
            has_executable |= path.name == "pbrain"
            if len(data) > 4 << 20:
                raise ValueError("Script budget exceeded")
            code.script(data, path.suffix)
        if code.size + libraries.size > MAX_TEXT:
            raise OverflowError("Combined code budget exceeded")
        try:
            weights.inspect(data, path.name, native=native, raw_tables=raw_tables)
        except (KeyError, AttributeError, ValueError, TypeError, RuntimeError, zlib.error, struct.error):
            failures.add("weights")
    # A shared runtime must not turn two different executable entry points
    # into a whole-program match. Retain a library only for library-only engines.
    if primary is not None:
        # Unreadable ancillary programs cannot invalidate the independent main image.
        failures.discard("code")
    program = (primary or code).finish()
    if not program and not has_executable:
        program = libraries.finish()
    else:
        skipped += library_count
    if program and skipped:
        program["omitted_libraries"] = skipped
    # A partial parse must never establish an exact or near-exact match.
    result = {
        "code": {} if "code" in failures else program,
        "weights": {} if "weights" in failures else weights.finish(),
    }
    if failures and not any(result.values()):
        raise ValueError("Static analysis failed")
    if failures:
        result["failures"] = sorted(failures)
    return result
