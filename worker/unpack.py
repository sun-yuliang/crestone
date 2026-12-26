"""Bounded package reader. Only the unprivileged worker extracts files."""

import gzip
import os
import shutil
import sys
import tarfile
import zlib
from pathlib import Path, PurePosixPath

MAX_UPLOAD = 256 << 20
MAX_BYTES = 1 << 30
MAX_ENTRIES = 4096


class ArchiveStream(gzip.GzipFile):
    def read(self, size):
        # Count decompressed headers, padding and data, including hidden PAX
        # entries. tarfile's streaming reader always requests fixed-size blocks.
        if size < 0 or self.tell() + size > MAX_BYTES + (16 << 20):
            raise ValueError
        return super().read(size)


class LimitedMember(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, *args):
        member = super().frombuf(*args)
        # Extended headers may be read in one allocation before iteration.
        if member.size < 0 or member.type == tarfile.GNUTYPE_SPARSE or (not member.isreg() and member.size > 65536):
            raise ValueError
        return member


def entries(source):
    """Yield each file only until the next header. All three readers enforce the same limits."""
    total = 0
    names = set()
    with (
        ArchiveStream(fileobj=source, mode="rb") as stream,
        tarfile.open(
            fileobj=stream,
            mode="r|",
            tarinfo=LimitedMember,
        ) as archive,
    ):
        for count, member in enumerate(archive, 1):
            name = PurePosixPath(member.name)
            total += member.size
            if (
                count > MAX_ENTRIES
                or len(member.name) > 512
                or len(name.parts) > 24
                or name.is_absolute()
                or ".." in name.parts
                or "\\" in member.name
                or "\0" in member.name
                or member.size < 0
                or total > MAX_BYTES
            ):
                raise ValueError("Invalid archive member or size")
            if member.isdir():
                if member.size:
                    raise ValueError("Invalid directory size")
                yield member, None
                continue
            if not name.parts or name in names or not member.isreg() or member.issparse():
                raise ValueError("Expected unique regular files")
            names.add(name)
            with archive.extractfile(member) as file:
                yield member, file
        # tarfile stops at the end marker. Check gzip's trailer and bound any trailing data.
        while stream.read(65536):
            pass


def unpack(archive, folder):
    for member, file in entries(archive):
        path = folder / member.name
        if file is None:
            path.mkdir(exist_ok=True, parents=True)
            continue
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open("xb") as out:
            shutil.copyfileobj(file, out, length=128 * 1024)
        path.chmod(0o755 if member.mode & 0o111 else 0o644)
    entry = folder / "pbrain"
    return entry.is_file() and os.access(entry, os.X_OK)


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    os.umask(0o022)
    try:
        ok = unpack(sys.stdin.buffer, Path("."))
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error, ValueError, OverflowError, RecursionError):
        sys.exit(2)
    except OSError as exc:
        import errno

        if exc.errno in (errno.EEXIST, errno.EISDIR, errno.ENOTDIR, errno.ENAMETOOLONG, errno.EINVAL):
            sys.exit(2)
        raise
    sys.exit(0 if ok else 3)
