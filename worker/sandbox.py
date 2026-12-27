"""One private gVisor instance and cgroup v2 leaf per player."""

import json
import os
import select
import subprocess
import tempfile
import time
import uuid
from array import array
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .gomoku import LIMIT, Fault
from .messages import collect, search_stats

RUNSC = ["runsc", "--network=none", "--platform=systrap", "--ignore-cgroups", "--overlay2=none"]


def groups():
    path = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split("::/")[1]
    if path == Path("/sys/fs/cgroup"):
        raise RuntimeError("Start inside a delegated service")
    control = path / "control"
    control.mkdir(exist_ok=True)
    (control / "cgroup.procs").write_text(str(os.getpid()))
    (path / "cgroup.subtree_control").write_text("+memory +pids +cpu")
    if "cpuset" in (path / "cgroup.controllers").read_text().split():
        (path / "cgroup.subtree_control").write_text("+cpuset")
    return path


def spec(package):
    return {
        "ociVersion": "1.0.2",
        "root": {"path": os.environ["ENGINE_ROOT"], "readonly": True},
        "process": {
            "user": {"uid": 65534, "gid": 65534},
            "noNewPrivileges": True,
            "cwd": "/engine",
            "env": ["PATH=/usr/bin:/bin", "HOME=/tmp", "LANG=C.UTF-8"],
            "args": ["/bin/sh", "-c", "echo READY; read go; exec ./pbrain"],
            "rlimits": [{"type": "RLIMIT_NOFILE", "soft": 256, "hard": 256}],
        },
        "mounts": [
            {"destination": "/proc", "type": "proc", "source": "proc"},
            {
                "destination": "/tmp",
                "type": "tmpfs",
                "source": "tmpfs",
                "options": ["size=67108864", "mode=1777", "noexec", "nosuid", "nodev"],
            },
            {
                "destination": "/engine",
                "type": "bind",
                "source": str(package),
                "options": ["rbind", "ro", "nosuid", "nodev"],
            },
        ],
        "linux": {"namespaces": [{"type": x} for x in ("pid", "ipc", "uts", "mount", "network")]},
    }


def freeze(group, paused):
    value = str(int(paused))
    (group / "cgroup.freeze").write_text(value)
    deadline = time.monotonic() + 2
    while f"frozen {value}" not in (group / "cgroup.events").read_text().splitlines():
        if time.monotonic() > deadline:
            raise RuntimeError("Freeze state not confirmed")
        time.sleep(0.0002)


class Brain:
    def __init__(self, group, send, recv):
        self.group, self.send, self.recv = group, send, recv
        self.used = 0
        self.limit = LIMIT
        self.pending = b""
        self.first = True

    def readable(self, timeout):
        return select.select([self.recv], [], [], timeout)[0]

    @property
    def ms(self):
        return min(self.limit, round(self.used * 1000))

    def line(self, deadline, report=None, stale=0):
        received = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Fault("timeout")
            if b"\n" not in self.pending:
                if not self.readable(remaining):
                    raise Fault("timeout")
                chunk = os.read(self.recv, 4096)
                if not chunk:
                    raise Fault("crash")
                received += len(chunk)
                if received > 65536:
                    raise Fault("protocol")
                self.pending += chunk
                continue
            raw, self.pending = self.pending.split(b"\n", 1)
            if not raw.startswith((b"DEBUG ", b"MESSAGE ")):
                return raw.strip().decode("ascii", "replace")
            if stale > 0:
                stale -= len(raw) + 1
            elif report is not None and raw.startswith(b"MESSAGE "):
                collect(report, raw.removesuffix(b"\r"))
                if self.limit != LIMIT:
                    search_stats(report, raw)

    def queued_bytes(self):
        # The Linux sandbox is frozen. Count late bytes in both buffers without
        # discarding protocol replies or bypassing the existing 64 KiB limit.
        import fcntl
        import termios

        queued = array("i", [0])
        fcntl.ioctl(self.recv, termios.FIONREAD, queued)
        return len(self.pending) + queued[0]

    def ask(self, text, *, report=None):
        command = (("go\n" if self.first else "") + text + "\n").encode()
        self.first = False
        stale = self.queued_bytes() if report is not None else 0
        freeze(self.group, False)
        start = time.monotonic()
        deadline = start + self.limit / 1000 - self.used
        try:
            if os.write(self.send, command) != len(command):
                raise Fault("protocol")
            response = self.line(deadline, report, stale)
            if time.monotonic() > deadline:
                raise Fault("timeout")
            return response
        except (BrokenPipeError, BlockingIOError):
            raise Fault("crash") from None
        finally:
            self.used += time.monotonic() - start
            freeze(self.group, True)
            if self.limit != LIMIT and out_of_memory(self.group):
                raise Fault("memory")


def out_of_memory(group):
    events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
    return int(events["oom"]) > 0 or int(events["oom_kill"]) > 0


def destroy(group, name):
    # Kill a frozen group directly. Thawing first would give it unmetered CPU time.
    (group / "cgroup.kill").write_text("1")
    subprocess.run([*RUNSC, "delete", "--force", name], check=True, timeout=10)
    deadline = time.monotonic() + 2
    while "populated 1" in (group / "cgroup.events").read_text().splitlines():
        if time.monotonic() > deadline:
            raise RuntimeError("Sandbox did not exit")
        time.sleep(0.01)


@contextmanager
def sandbox(package, parent, *, memory=1 << 30):
    name = "brain-" + uuid.uuid4().hex
    # Register cleanup immediately, including partial setup and cancellation.
    with ExitStack() as resources:
        bundle = Path(resources.enter_context(tempfile.TemporaryDirectory(dir=package.parent)))
        (bundle / "config.json").write_text(json.dumps(spec(package)))
        group = parent / name
        group.mkdir()
        resources.callback(group.rmdir)
        (group / "memory.max").write_text(str(memory))
        (group / "memory.swap.max").write_text("0")
        (group / "pids.max").write_text("128")
        (group / "memory.oom.group").write_text("1")
        # Move the launcher before it creates any gofer or sandbox threads.
        with ExitStack() as launcher:
            stdin, send = os.pipe()
            launcher.callback(os.close, stdin)
            resources.callback(os.close, send)
            recv, stdout = os.pipe()
            launcher.callback(os.close, stdout)
            resources.callback(os.close, recv)
            os.set_blocking(send, False)
            resources.callback(destroy, group, name)
            subprocess.run(
                [
                    "sh",
                    "-ec",
                    'echo $$ > "$1/cgroup.procs"; shift; exec "$@"',
                    "launcher",
                    str(group),
                    *RUNSC,
                    "create",
                    "--bundle",
                    bundle,
                    name,
                ],
                stdin=stdin,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=15,
            )
        subprocess.run([*RUNSC, "start", name], check=True, timeout=10)
        state = json.loads(subprocess.check_output([*RUNSC, "state", name], timeout=5))
        if str(state["pid"]) not in (group / "cgroup.procs").read_text().splitlines():
            raise RuntimeError("Sandbox escaped resource group")
        if os.sched_getaffinity(state["pid"]) != os.sched_getaffinity(0):
            raise RuntimeError("Sandbox CPU affinity changed")
        brain = Brain(group, send, recv)
        try:
            if brain.line(time.monotonic() + 5) != "READY":
                raise RuntimeError("Sandbox handshake failed")
        except Fault as exc:
            raise RuntimeError("Sandbox could not start") from exc
        freeze(group, True)
        yield brain
