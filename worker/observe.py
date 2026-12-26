"""Match cancellation and a public, sandbox-local runtime check."""

import json
import logging
import multiprocessing
import re
import select
import socket
import subprocess
import tempfile
import time
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError

from .gomoku import Fault
from .sandbox import sandbox

# Read visible instructions inside the same runtime as the player.
PROBE = """#!/bin/sh
. /etc/os-release
cpu=$(uname -m)
libc=$(getconf GNU_LIBC_VERSION 2>/dev/null)
if [ -z "$libc" ] && [ -e /lib/ld-musl-x86_64.so.1 ]; then libc=musl; fi
cpp=$(readlink /usr/lib/x86_64-linux-gnu/libstdc++.so.6)
flags=$(grep -m1 '^flags' /proc/cpuinfo)
ext=
for feature in sse2 sse4_2 popcnt avx avx2 fma bmi1 bmi2 avx512f avx512dq avx512cd avx512bw avx512vl avx512_vnni; do
    case " $flags " in *" $feature "*) ext="$ext $feature";; esac
done
printf '%s | %s | %s | %s |%s\\n' "$PRETTY_NAME" "$cpu" "$libc" "${cpp##*/}" "$ext"
"""


def processor():
    # gVisor can hide the brand. Export only a recognized product name, never
    # the raw host report, topology, serial numbers or host instruction flags.
    try:
        with Path("/proc/cpuinfo").open() as info:
            name = next((line.partition(":")[2].strip() for line in info if line.startswith("model name")), "")
    except OSError:
        return ""
    match = re.fullmatch(r"AMD EPYC ([0-9A-Z]{4,6})(?: \d+-Core Processor)?", name)
    if not match:
        return ""
    generation = {"9T95": " (5th Gen EPYC, Zen 5c)"}.get(match[1], "")
    return f"AMD EPYC {match[1]}{generation}"


def capabilities(parent):
    try:
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "probe"
            package.mkdir(mode=0o755)
            program = package / "pbrain"
            program.write_text(PROBE, newline="\n")
            program.chmod(0o755)
            with sandbox(package, parent) as brain:
                fields = brain.ask("").split("|")
                if len(fields) == 5:
                    return [field.strip() for field in fields] + [processor()]
    except (Fault, OSError, RuntimeError, subprocess.SubprocessError):
        logging.getLogger(__name__).warning("Sandbox capability check unavailable")
    return None


class Cancelled(Exception):
    """The slot must release both sandboxes without reporting a game."""


class SlotSignals:
    """One shared lease per slot, plus local notifications for cancellation and wake-up."""

    def __init__(self):
        self.lease = multiprocessing.Array("c", 37)
        self.reader, self.writer = socket.socketpair(type=socket.SOCK_DGRAM)
        self.writer.setblocking(False)

    def notify(self, retired_or_lease):
        # The next batch check also detects retired leases if the buffer is full.
        with suppress(BlockingIOError):
            self.writer.send(str(retired_or_lease).encode("ascii"))

    def wait(self, job, timeout, engine=None):
        deadline = time.monotonic() + timeout
        readers = [self.reader] if engine is None else [self.reader, engine]
        while True:
            ready = select.select(readers, [], [], max(0, deadline - time.monotonic()))[0]
            if self.reader not in ready:
                return bool(ready)
            message = self.reader.recv(128).decode("ascii")
            if job is None:
                return True
            if message == job["lease"] or message in map(str, job["versions"]):
                raise Cancelled


def check_leases(slots, send):
    # Snapshot the token alongside its slot. A late response for the previous
    # game cannot cancel a new lease, even if the slot has already refilled.
    active = [(slot, token.decode("ascii")) for slot in slots if (token := slot.lease.value)]
    if not active:
        return
    try:
        with send("/leases/", [token for _, token in active], timeout=2) as response:
            data = json.load(response)
    except HTTPError as exc:
        exc.close()
        return
    except (OSError, HTTPException, ValueError):
        # A temporary outage is not a cancellation. Settlement checks the lease again.
        return
    if not isinstance(data, dict) or not isinstance(data.get("revoked"), list):
        return
    for index in data["revoked"]:
        if type(index) is int and 0 <= index < len(active):
            slot, token = active[index]
            slot.notify(token)
