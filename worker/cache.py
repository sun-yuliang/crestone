"""Process-shared, read-only engine packages on a private local Linux filesystem."""

import hashlib
import logging
import multiprocessing
import os
import re
import shutil
import stat
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .fairness import fingerprint
from .unpack import MAX_BYTES, MAX_UPLOAD

logger = logging.getLogger(__name__)
RESERVE = 4 << 30
BUILD_SPACE = MAX_UPLOAD + MAX_BYTES + (64 << 20)
ENTRY = re.compile(r"v[0-9]+-[0-9a-f]{64}")
BUILD = re.compile(r"building-[0-9]+")
DAMAGED = (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError)


@contextmanager
def locked(directory, *, shared=False, blocking=True):
    import fcntl

    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode if blocking else mode | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def discard(path):
    if os.geteuid():
        # Unprivileged maintenance and tests need owner write access to unlink children.
        for directory, _, _ in os.walk(path):
            os.chmod(directory, 0o700)
    shutil.rmtree(path)


def remove_idle(path):
    # The caller holds the namespace lock. Never follow a damaged top-level link.
    if not stat.S_ISDIR(path.lstat().st_mode):
        path.unlink()
        return True
    try:
        with locked(path, blocking=False):
            discard(path)
    except BlockingIOError:
        return False
    return True


def snapshot(folder, *, seal=False):
    """Check the complete tree, including names, modes and same-length rewrites, without reading weights."""
    stamp = hashlib.sha256()
    used = 0

    def visit(path):
        nonlocal used
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError("Unexpected package file")
        mode = 0o555 if directory or info.st_mode & 0o111 else 0o444
        if seal:
            os.chown(path, os.geteuid(), os.getegid(), follow_symlinks=False)
            path.chmod(mode)
            info = path.lstat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode:
            raise ValueError("Unexpected package permissions")
        used += max(4096, (info.st_size + 4095) // 4096 * 4096)
        stamp.update(os.fsencode(path.relative_to(folder)) + b"\0")
        stamp.update(str((info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns)).encode())
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)

    visit(folder)
    entry = (folder / "pbrain").lstat()
    if not stat.S_ISREG(entry.st_mode) or not entry.st_mode & stat.S_IXOTH:
        raise ValueError("Missing executable")
    return stamp.hexdigest(), used


class EngineCache:
    """The root lock serializes names only. Directory locks pin readers across renames and process exits."""

    def __init__(self, root, limit=8 << 30):
        self.root = Path(root).absolute()
        if limit <= 0:
            raise ValueError("Expected a positive engine cache limit")
        self.limit = limit
        self.started = time.time_ns()
        self.counters = multiprocessing.Array("Q", 7)
        self.trim()

    def count(self, hits=0, misses=0, downloads=0, received=0, reused=0, repairs=0, evictions=0):
        with self.counters.get_lock():
            for i, value in enumerate((hits, misses, downloads, received, reused, repairs, evictions)):
                if value:
                    self.counters[i] += value

    def report(self):
        hits, misses, downloads, received, reused, repairs, evictions = self.counters[:]
        logger.info(
            "Engine cache hits=%d misses=%d hit_rate=%.2f%% downloads=%d received_bytes=%d "
            "reused_bytes=%d repairs=%d evictions=%d",
            hits,
            misses,
            hits * 100 / max(1, hits + misses),
            downloads,
            received,
            reused,
            repairs,
            evictions,
        )

    def trim(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise RuntimeError("Engine cache must be a private worker directory")
        with locked(self.root):
            self._trim()

    def _trim(self, extra=0):
        admitting = bool(extra)
        used = 0
        candidates = []
        for path in self.root.iterdir():
            if BUILD.fullmatch(path.name):
                if not remove_idle(path):
                    extra += BUILD_SPACE
                continue
            if not ENTRY.fullmatch(path.name):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError
                size, *_ = self._metadata(path)
            except DAMAGED:
                if remove_idle(path):
                    self.count(repairs=1)
                continue
            size += 8192  # Wrapper directory and metadata.
            used += size
            candidates.append((info.st_mtime_ns, path, size))
        target = RESERVE + extra
        for _, path, size in sorted(candidates):
            if used <= self.limit and shutil.disk_usage(self.root).free >= target:
                break
            if remove_idle(path):
                used -= size
                self.count(evictions=1)
        if admitting and shutil.disk_usage(self.root).free < target:
            raise OSError("Insufficient disk space for package preparation")

    @staticmethod
    def _metadata(path):
        marker = path / "ready"
        info = marker.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 256:
            raise ValueError("Invalid cache metadata")
        size, length, stamp, digest = marker.read_text("ascii").split()
        if not (
            int(size) > 0
            and 0 < int(length) <= MAX_UPLOAD
            and re.fullmatch("[0-9a-f]{64}", stamp)
            and re.fullmatch("[0-9a-f]{64}", digest)
        ):
            raise ValueError("Invalid cache metadata")
        return int(size), int(length), stamp, digest

    def _hit(self, path, expected):
        import fcntl

        size, length, stamp, digest = self._metadata(path)
        if (expected and digest != expected) or snapshot(path / "engine") != (stamp, size):
            raise ValueError("Stale package")
        # Rehash once after a worker restart, even if the filesystem preserved stale metadata.
        with (path / "ready").open("rb") as marker:
            fcntl.flock(marker, fcntl.LOCK_EX)
            if os.fstat(marker.fileno()).st_mtime_ns != self.started:
                if fingerprint(path / "engine") != digest:
                    raise ValueError("Damaged engine content")
                os.utime(marker.fileno(), ns=(self.started, self.started))
        os.utime(path)
        self.count(hits=1, reused=length)
        return (stamp, size), digest

    def _acquire(self, pins, job, path, expected, building):
        """Pin a hit or reserve a staging directory. Never wait for a download under the root lock."""
        deadline = time.monotonic() + (40 if job.get("practice") else 120)
        while True:
            waiting = False
            with locked(self.root):
                if path and os.path.lexists(path):
                    if not stat.S_ISDIR(path.lstat().st_mode):
                        path.unlink()
                        self.count(repairs=1)
                        continue
                    pins.enter_context(locked(path, shared=True))
                elif not os.path.lexists(building) or remove_idle(building):
                    self._trim(BUILD_SPACE)
                    building.mkdir(mode=0o700)
                    pins.enter_context(locked(building, shared=True))
                    self.count(misses=1)
                    return None
                else:
                    # A live builder holds the staging directory lock until atomic publication.
                    if time.monotonic() >= deadline or (job.get("practice") and job["cancelled"]()):
                        raise TimeoutError("Waiting for package preparation")
                    waiting = True
            if waiting:
                time.sleep(0.05)
                continue
            try:
                return self._hit(path, expected)
            except DAMAGED:
                with locked(self.root):
                    pins.close()
                    if not remove_idle(path):
                        raise RuntimeError("Damaged package is in use") from None
                    self.count(repairs=1)

    @contextmanager
    def package(self, job, version, fetch):
        if type(version) is not int or version <= 0:
            raise ValueError("Invalid package version")
        validating = len(job.get("versions", ())) == 1
        key = job["cache_keys"][str(version)]
        expected = key if re.fullmatch("[0-9a-f]{64}", key) else None
        # Older releases have a creation timestamp instead of a content digest.
        identity = expected or hashlib.sha256(key.encode()).hexdigest()
        path = self.root / f"v{version}-{identity}"
        building = self.root / f"building-{version}"
        with ExitStack() as pins:
            hit = self._acquire(pins, job, path if key and not validating else None, expected, building)
            if hit:
                before, digest = hit
                folder = path / "engine"
            else:
                # Keep cleanup registered until the staged tree becomes a complete entry.
                with ExitStack() as cleanup:
                    cleanup.callback(self._abandon, building)
                    folder = building / "engine"
                    length = fetch(job, version, folder, self)
                    before = snapshot(folder, seal=True)
                    digest = fingerprint(folder)
                    if expected and digest != expected:
                        raise RuntimeError("Package differs from the validated release")
                    if validating:
                        # A failed sandbox check must never publish a candidate.
                        try:
                            yield folder, digest
                        finally:
                            if snapshot(folder) != before:
                                raise RuntimeError("Engine changed during validation")
                        path = self.root / f"v{version}-{digest}"
                    elif not key:
                        # A legacy practice job without any release identity is never persisted.
                        yield folder, digest
                        return
                    stamp, size = before
                    marker = building / "ready"
                    marker.write_text(f"{size} {length} {stamp} {digest}\n", "ascii")
                    os.utime(marker, ns=(self.started, self.started))
                    with locked(self.root):
                        # The original validation result may have been lost in transit.
                        if validating and os.path.lexists(path):
                            return
                        building.rename(path)
                        cleanup.pop_all()
                        self._trim()
                    if validating:
                        return
                    folder = path / "engine"

            yield folder, digest
            if snapshot(folder) != before:
                raise RuntimeError("Engine changed during use")

    def _abandon(self, building):
        with locked(self.root):
            discard(building)
