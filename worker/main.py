"""Pin validation, match slots and interactive practice to independent CPUs."""

import json
import logging
import multiprocessing
import os
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
from functools import partial
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from . import practice
from .cache import RESERVE, EngineCache
from .gomoku import SAMPLE_OPENING, Fault, play, validate
from .observe import Cancelled, SlotSignals, capabilities, check_leases
from .sandbox import groups, sandbox
from .unpack import MAX_UPLOAD

logger = logging.getLogger(__name__)
MIN_GAME_INTERVAL = 1.0


class GamePacer:
    """Space individual game starts across both legs and consecutive jobs in one slot."""

    def __init__(self):
        self.next_start = 0.0

    def wait(self, signals=None, job=None):
        remaining = self.next_start - time.monotonic()
        if remaining > 0:
            if signals:
                signals.wait(job, remaining)
            else:
                time.sleep(remaining)
        # Idle or slow games never earn a burst of extra starts.
        self.next_start = time.monotonic() + MIN_GAME_INTERVAL


class NoRedirect(HTTPRedirectHandler):
    # A queue credential must never follow even a same-site redirect.
    def redirect_request(self, *args):
        return None


def request(path, data=None, lease="", *, timeout=60):
    headers = {"Authorization": "Bearer " + os.environ["WORKER_TOKEN"], "X-Lease": lease}
    address = os.environ["QUEUE_URL"]
    if not address.startswith("https://"):
        raise RuntimeError("HTTPS required")
    body = None if data is None else json.dumps(data).encode()
    context = ssl.create_default_context(cafile=os.getenv("QUEUE_CA"))
    opener = build_opener(NoRedirect, HTTPSHandler(context=context))
    return opener.open(Request(address + path, body, headers), timeout=timeout)


def fetch(job, version, folder, cache):
    folder.mkdir()
    with tempfile.TemporaryFile(dir=folder.parent) as archive:
        interactive = job.get("practice")
        prefix = "play" if interactive else job["id"]
        path = f"/{prefix}/package/{version}/"
        deadline = time.monotonic() + 40
        options = {"timeout": 10} if interactive else {}
        received = 0
        try:
            with request(path, lease=job["lease"], **options) as response:
                while chunk := response.read(1 << 18):
                    received += len(chunk)
                    if interactive and (job["cancelled"]() or time.monotonic() >= deadline):
                        raise TimeoutError("Practice download expired")
                    if received > MAX_UPLOAD:
                        raise Fault("archive")
                    archive.write(chunk)
                length = response.headers.get("Content-Length")
                if not length or not length.isdecimal() or received != int(length):
                    raise OSError("Truncated transfer")
        finally:
            cache.count(downloads=1, received=received)
        archive.seek(0)
        if interactive and job["cancelled"]():
            raise TimeoutError("Practice request cancelled")
        os.chown(folder, 65534, 65534)
        # Signals, timeouts and storage failures are infrastructure errors.
        result = subprocess.run(
            [sys.executable, "-I", Path(__file__).with_name("unpack.py")],
            stdin=archive,
            cwd=folder,
            user=65534,
            group=65534,
            extra_groups=[],
            env={},
            timeout=15 if interactive else 50,
            check=False,
        )
        if result.returncode in (2, 3):
            raise Fault("entry" if result.returncode == 3 else "archive")
        result.check_returncode()
    return received


def package(job, version, cache):
    return cache.package(job, version, fetch)


def execute(job, cache, parent, pacer, signals=None):
    if len(job["versions"]) == 1:
        stage = ""
        try:
            with package(job, job["versions"][0], cache) as (folder, digest):
                for stage in ("BEGIN", "TURN", "BOARD"):
                    with sandbox(folder, parent) as player:
                        if stage == "BOARD":
                            validate(player, True, opening=SAMPLE_OPENING)
                        else:
                            validate(player, stage == "TURN")
                result = {"status": "passed", "fingerprint": digest, "sketch": []}
                try:
                    result["play_check"] = practice.compatibility(folder, parent)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    logger.exception("Optional check deferred to the practice worker")
                return result
        except Fault as e:
            return {"status": str(e), **({"stage": stage} if stage else {})}
    a, b = job["versions"]
    if job["black"] not in (a, b):
        raise RuntimeError("Invalid color assignment")
    black, white = (a, b) if job["black"] == a else (b, a)
    if signals:
        signals.wait(job, 0)
    try:
        with package(job, black, cache) as (first, _), package(job, white, cache) as (second, _):
            if signals:
                signals.wait(job, 0)
            with sandbox(first, parent) as p1, sandbox(second, parent) as p2:
                # Pace actual referee starts, independent of how long either sandbox took to boot.
                pacer.wait(signals, job)
                if signals:
                    # Wake even a blocked first move without charging a timeout or
                    # bypassing the normal cgroup teardown on either side.
                    p1.readable = partial(signals.wait, job, engine=p1.recv)
                    p2.readable = partial(signals.wait, job, engine=p2.recv)
                game = play(p1, p2, job["opening"])
    except Fault as exc:
        raise RuntimeError("Could not reload a validated package") from exc
    # Protocol 5 servers validate the game keys strictly but ignore extra envelope fields.
    result = {"game": game, "black": black}
    if game and "reports" in game:
        result["reports"] = game.pop("reports")
    return result


def report_result(job, result, listeners=()):
    # Keep a computed result across transient failures. A consumed or expired
    # lease returns 409 and must go through the normal claim path again.
    while True:
        try:
            with request(f"/{job['id']}/result/", result, job["lease"]) as response:
                if listeners and "X-Retired-Version" in response.headers:
                    for signals in listeners:
                        signals.notify(response.headers["X-Retired-Version"])
                if result["refill"] and response.status == 200:
                    return json.load(response)
                return None
        except HTTPError as exc:
            exc.close()
            if exc.code < 500:
                raise
        except (OSError, HTTPException):
            pass
        time.sleep(5)


def slot_loop(slot, parent, cache, signals=None, runtime=None, listeners=()):
    updated = None
    resume = True
    job = None
    completed = 0
    pacer = GamePacer()
    while True:
        memory = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
        needed = (2 if slot else 1) * (1 << 20) + (256 << 10)
        if memory < needed or min(shutil.disk_usage(p).free for p in (cache.root, tempfile.gettempdir())) < RESERVE:
            time.sleep(5)
            continue
        if job is None:
            claim = {"slot": slot, "resume": resume, "protocol": 5}
            if not slot and runtime and (updated is None or time.monotonic() - updated >= 60):
                claim["runtime"] = runtime
                updated = time.monotonic()
            with request("/claim/", claim) as response:
                if response.status != 204:
                    job = json.load(response)
            if job is None:
                if signals:
                    signals.wait(None, 2)
                else:
                    time.sleep(2)
                continue
            resume = False
        try:
            if signals:
                signals.lease.value = job["lease"].encode("ascii")
            try:
                result = execute(job, cache, parent, pacer, signals)
            finally:
                if signals:
                    signals.lease.value = b""
            result["refill"] = slot > 0
            next_job = report_result(job, result, listeners)
        except (Cancelled, HTTPError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
                if exc.code not in (404, 409):
                    raise
            job = None
            continue
        completed += 1
        if not slot or completed == 1 or completed % 1000 == 0:
            logger.info("Slot %d reported job %d (%d completed)", slot, job["id"], completed)
        job = next_job


def run_slot(slot, cpu, parent, signals, listeners, cache):
    os.sched_setaffinity(0, {cpu})
    if slot == 0:
        os.nice(10)
    runtime = None if slot else capabilities(parent)
    logger.info("Slot %d on CPU %d (%s)", slot, cpu, "match" if slot else "validation")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        try:
            slot_loop(slot, parent, cache, signals, runtime, listeners)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, HTTPException):
            logger.exception("Slot %d interrupted, retrying without scoring", slot)
            time.sleep(5)


def allocation(available):
    if set(range(8)) <= set(available):
        return list(range(7)), 7
    # A smaller development host can still run its existing match service.
    return sorted(available), None


def main():
    cpus, interactive = allocation(os.sched_getaffinity(0))
    if len(cpus) < 2:
        raise RuntimeError("At least two available CPUs are required")
    parent = groups()
    os.sched_setaffinity(0, {cpus[0]})
    logger.info("Starting %d match slots and one validator", len(cpus) - 1)
    context = multiprocessing.get_context("fork")
    children = []
    human = None
    cache = EngineCache(
        os.getenv("ENGINE_CACHE_DIR", "/var/cache/crestone/engines"),
        int(os.getenv("ENGINE_CACHE_MIB", "8192")) << 20,
    )
    next_report = time.monotonic() + 60
    slots = [SlotSignals() for _ in cpus[1:]]
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for slot, cpu in enumerate(cpus):
            signals = slots[slot - 1] if slot else None
            listeners = () if slot else slots
            child = context.Process(
                target=run_slot, args=(slot, cpu, parent, signals, listeners, cache), name=f"slot-{slot}"
            )
            child.start()
            children.append(child)
        while all(child.is_alive() for child in children):
            if interactive is not None and (human is None or not human.is_alive()):
                if human is not None:
                    human.join()
                    human = None
                try:
                    process = context.Process(
                        target=practice.run,
                        args=(interactive, parent, request, partial(package, cache=cache)),
                        name="practice",
                    )
                    process.start()
                    human = process
                except OSError:
                    logger.exception("Unable to start practice worker")
            time.sleep(2)
            check_leases(slots, request)
            if time.monotonic() >= next_report:
                cache.report()
                try:
                    cache.trim()
                except OSError:
                    logger.exception("Engine cache cleanup deferred")
                next_report = time.monotonic() + 60
        raise RuntimeError("A worker process exited unexpectedly")
    finally:
        if human is not None and human.pid:
            children.append(human)
        for child in children:
            child.terminate()
        for child in children:
            child.join(timeout=5)
        cache.report()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
