"""A single CPU runs all practice searches, including cold starts and optional backfills."""

import json
import logging
import os
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from uuid import uuid4

from .gomoku import PLAY_CAPACITY, PLAY_MEMORY, PLAY_POOL, Fault, move, place, validate
from .sandbox import destroy, sandbox

logger = logging.getLogger(__name__)
HOST_RESERVE = 1 << 30


def has_headroom():
    # This is a point-in-time admission check, not a reservation across match slots.
    free_kib = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
    return free_kib * 1024 >= HOST_RESERVE + PLAY_MEMORY


def compatibility(package, parent, memory=PLAY_MEMORY):
    checks = {}
    for stage in ("BEGIN", "TURN"):
        try:
            with sandbox(package, parent, memory=memory) as brain:
                validate(brain, stage == "TURN", practice_memory=memory)
            checks[stage] = "passed"
        except Fault as exc:
            checks[stage] = str(exc)
    return checks


def pool_group(parent, cpu):
    group = parent / "practice"
    group.mkdir(exist_ok=True)
    # A killed worker cannot run its ExitStacks. Reap only this pool's leaves
    # before the replacement is allowed to accept another turn.
    for orphan in group.glob("brain-*"):
        destroy(orphan, orphan.name)
        orphan.rmdir()
    (group / "memory.max").write_text(str(PLAY_POOL))
    (group / "memory.swap.max").write_text("0")
    (group / "cgroup.subtree_control").write_text("+memory +pids +cpu")
    if (group / "cpuset.cpus").exists():
        (group / "cpuset.cpus").write_text(str(cpu))
    return group


class Players:
    """Only the executor thread touches engine pipes. Every retained brain is frozen."""

    def __init__(self, group, worker, package):
        self.group, self.worker = group, worker
        self.package = package
        self.seats = {}
        self.progress = None
        self.cancelled = False

    def release(self, keep):
        with ExitStack() as closing:
            for key in set(self.seats) - set(keep):
                stack, _, _, _ = self.seats.pop(key)
                closing.callback(stack.close)

    def load(self, job):
        version = job["version"]
        source = {
            "lease": self.worker,
            "cache_keys": {str(version): job["digest"]},
            "practice": True,
            "cancelled": lambda: self.cancelled,
        }
        return self.package(source, version)

    def turn(self, job):
        key, release = job.get("id"), (job["version"], job.get("digest"))
        # After an undo the new seat starts with START + BOARD, not the old
        # process's search history. This does not require TAKEBACK support.
        first = key not in self.seats
        if first:
            if len(self.seats) >= PLAY_CAPACITY or not has_headroom():
                return {"fault": "busy"}
            with ExitStack() as resources:
                try:
                    package, _ = resources.enter_context(self.load(job))
                except Fault as exc:
                    raise RuntimeError("Could not reload a validated package") from exc
                if self.cancelled:
                    return {"fault": "unavailable"}
                # Downloads can take seconds. Recheck even when the package was cached.
                if not has_headroom():
                    return {"fault": "busy"}
                if job.get("check"):
                    return {"play_check": compatibility(package, self.group)}
                brain = resources.enter_context(sandbox(package, self.group, memory=PLAY_MEMORY))
                self.seats[key] = (resources.pop_all(), brain, release, job["moves"][:-1])
        resources, brain, expected, previous = self.seats[key]
        if expected != release or previous != job["moves"][:-1] or self.cancelled:
            return {"fault": "unavailable"}
        board = {tuple(m): i % 2 for i, m in enumerate(job["moves"])}
        color = len(board) % 2
        report = {}
        self.progress = report
        point = move(brain, board, color, first, report, practice_memory=PLAY_MEMORY)
        place(board, point, color)
        self.seats[key] = (resources, brain, release, [*job["moves"], list(point)])
        return {"point": list(point), "ms": brain.ms, "report": report}

    def execute(self, job):
        try:
            return self.turn(job)
        except Fault as exc:
            return {"fault": str(exc)}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, HTTPException):
            logger.exception("Practice turn unavailable")
            return {"fault": "unavailable"}


def heartbeat(request, worker, body):
    # Retry the same delivery only. A brief network failure must not destroy
    # the other nine frozen sandboxes or run an engine turn a second time.
    for attempt in range(3):
        try:
            with request("/play/poll/", body, worker, timeout=3) as response:
                return json.load(response)
        except HTTPError as exc:
            exc.close()
            if exc.code < 500 or attempt == 2:
                raise
        except (OSError, HTTPException, ValueError):
            if attempt == 2:
                raise
        time.sleep(0.15 * (attempt + 1))


def serve(group, request, package, stopping):
    worker = str(uuid4())

    def pulse(body):
        return heartbeat(request, worker, body)

    with ExitStack() as cleanup:
        players = Players(group, worker, package)
        cleanup.callback(players.release, [])
        # Control traffic must never consume the engine's one-second clock.
        executor = cleanup.enter_context(ThreadPoolExecutor(max_workers=1))
        reply = None
        while not stopping():
            if reply is None:
                reply = pulse({"ready": True, "wait": True})
                players.release(reply["keep"])
            if stopping():
                return
            if not (job := reply["job"]):
                # SQLite and older Web processes do not offer notification waits.
                if not reply.get("waited"):
                    time.sleep(0.22 if reply["keep"] else 0.65)
                reply = None
                continue
            task = {k: v for k, v in job.items() if k in ("id", "ticket", "version", "check")}
            players.progress, players.cancelled = None, False
            future = executor.submit(players.execute, job)
            sent, updated = None, time.monotonic()
            while not wait([future], timeout=0.12).done:
                if stopping():
                    players.cancelled = True
                    return
                progress = players.progress
                if progress == sent and time.monotonic() - updated < 0.4:
                    continue
                sent = None if progress is None else progress.copy()
                reply = pulse({"task": task, "progress": sent})
                updated = time.monotonic()
                if job.get("id") and job["id"] not in reply["keep"]:
                    players.cancelled = True
            result = future.result()
            reply = pulse({"task": task, "result": result, "ready": True})
            keep = set(reply["keep"])
            if result.get("fault"):
                keep.discard(job.get("id"))
            players.release(keep)
            if not reply.get("job"):
                reply = None
            if job.get("check") and "play_check" not in result:
                time.sleep(2)


def run(cpu, parent, request, package):
    os.sched_setaffinity(0, {cpu})
    # Both the supervisor and the service manager may send SIGTERM. Never
    # interrupt ExitStack teardown or restart a pool while it is shutting down.
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    while not stopping:
        try:
            serve(pool_group(parent, cpu), request, package, lambda: stopping)
        except HTTPError as exc:
            exc.close()
            if stopping:
                return
            logger.warning("Practice queue returned HTTP %s, retrying", exc.code)
        except Exception:
            if stopping:
                logger.exception("Practice worker interrupted during shutdown")
                return
            logger.exception("Practice worker interrupted, retrying independently")
        if not stopping:
            time.sleep(3)
