"""Pin validation, match slots and interactive practice to independent CPUs."""

import json
import logging
import multiprocessing
import os
import re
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
from .fairness import fingerprint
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


def download(job, version, root):
    folder = root / str(version)
    if folder.exists():
        return folder
    folder.mkdir()
    with tempfile.TemporaryFile(dir=root) as archive:
        interactive = job.get("practice")
        prefix = "play" if interactive else job["id"]
        path = f"/{prefix}/package/{version}/"
        deadline = time.monotonic() + 40
        options = {"timeout": 10} if interactive else {}
        with request(path, lease=job["lease"], **options) as response:
            while chunk := response.read(1 << 18):
                if interactive and (job["cancelled"]() or time.monotonic() >= deadline):
                    raise TimeoutError("Practice download expired")
                if archive.tell() + len(chunk) > MAX_UPLOAD:
                    raise Fault("archive")
                archive.write(chunk)
            length = response.headers.get("Content-Length")
            if not length or not length.isdecimal() or archive.tell() != int(length):
                raise OSError("Truncated transfer")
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
    expected = job["cache_keys"][str(version)]
    if re.fullmatch("[0-9a-f]{64}", expected) and fingerprint(folder) != expected:
        raise RuntimeError("Package differs from the validated release")
    return folder


def execute(job, root, parent, pacer, signals=None):
    if len(job["versions"]) == 1:
        stage = ""
        try:
            package = download(job, job["versions"][0], root)
            for stage in ("BEGIN", "TURN", "BOARD"):
                with sandbox(package, parent) as player:
                    if stage == "BOARD":
                        validate(player, True, opening=SAMPLE_OPENING)
                    else:
                        validate(player, stage == "TURN")
        except Fault as e:
            return {"status": str(e), **({"stage": stage} if stage else {})}
        # A failed or unavailable optional check never revokes a ladder pass.
        result = {"status": "passed", "fingerprint": fingerprint(package), "sketch": []}
        try:
            result["play_check"] = practice.compatibility(package, parent)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            logger.exception("Optional check deferred to the practice worker")
        return result
    a, b = job["versions"]
    if job["black"] not in (a, b):
        raise RuntimeError("Invalid color assignment")
    black, white = (a, b) if job["black"] == a else (b, a)
    if signals:
        signals.wait(job, 0)
    try:
        first, second = [download(job, version, root) for version in (black, white)]
    except Fault as exc:
        # Both packages already passed validation. A broken transfer must
        # interrupt the slot, never produce a loss or stop unrelated slots.
        raise RuntimeError("Could not reload a validated package") from exc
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
    # Protocol 5 servers validate the game keys strictly but ignore extra envelope fields.
    result = {"game": game, "black": black}
    if game and "reports" in game:
        result["reports"] = game.pop("reports")
    return result


def discard_stale(root, cached, current):
    for folder in root.iterdir():
        if folder.name not in current or current[folder.name] != cached.get(folder.name):
            shutil.rmtree(folder)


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


def slot_loop(slot, parent, signals=None, runtime=None, listeners=()):
    updated = None
    cached = {}
    resume = True
    job = None
    completed = 0
    pacer = GamePacer()
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        while True:
            memory = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
            needed = (2 if slot else 1) * (1 << 20) + (256 << 10)
            if shutil.disk_usage(root).free < 4 << 30 or memory < needed:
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
                if slot:
                    keys = job["cache_keys"]
                    discard_stale(root, cached, keys)
                    cached = keys
                    signals.lease.value = job["lease"].encode("ascii")
                    try:
                        result = execute(job, root, parent, pacer, signals)
                    finally:
                        signals.lease.value = b""
                else:
                    with tempfile.TemporaryDirectory(dir=root) as scratch:
                        result = execute(job, Path(scratch), parent, pacer)
                result["refill"] = slot > 0
                next_job = report_result(job, result, listeners)
            except (Cancelled, HTTPError) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                    if exc.code not in (404, 409):
                        raise
                # A cancelled download may have left a partial cache directory.
                cached = {}
                job = None
                continue
            completed += 1
            if not slot or completed == 1 or completed % 1000 == 0:
                logger.info("Slot %d reported job %d (%d completed)", slot, job["id"], completed)
            job = next_job


def run_slot(slot, cpu, parent, signals, listeners):
    os.sched_setaffinity(0, {cpu})
    if slot == 0:
        os.nice(10)
    runtime = None if slot else capabilities(parent)
    logger.info("Slot %d on CPU %d (%s)", slot, cpu, "match" if slot else "validation")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        try:
            slot_loop(slot, parent, signals, runtime, listeners)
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
    scratch = None
    slots = [SlotSignals() for _ in cpus[1:]]
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for slot, cpu in enumerate(cpus):
            signals = slots[slot - 1] if slot else None
            listeners = () if slot else slots
            child = context.Process(
                target=run_slot, args=(slot, cpu, parent, signals, listeners), name=f"slot-{slot}"
            )
            child.start()
            children.append(child)
        while all(child.is_alive() for child in children):
            if interactive is not None and (human is None or not human.is_alive()):
                if human is not None:
                    human.join()
                    human = None
                if scratch:
                    scratch.cleanup()
                # Let the supervisor reclaim private files even after SIGKILL.
                try:
                    scratch = tempfile.TemporaryDirectory(prefix="practice-", ignore_cleanup_errors=True)
                    process = context.Process(
                        target=practice.run,
                        args=(interactive, parent, request, download, scratch.name),
                        name="practice",
                    )
                    process.start()
                    human = process
                except OSError:
                    logger.exception("Unable to start practice worker")
            time.sleep(2)
            check_leases(slots, request)
        raise RuntimeError("A worker process exited unexpectedly")
    finally:
        if human is not None and human.pid:
            children.append(human)
        for child in children:
            child.terminate()
        for child in children:
            child.join(timeout=5)
        if scratch:
            scratch.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
