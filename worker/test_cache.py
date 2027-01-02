import hashlib
import multiprocessing
import os
import sys
import time
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from . import cache, main, practice
from .fairness import content_digest, fingerprint
from .gomoku import Fault


def job(version=1, data=b"test"):
    digest = content_digest([hashlib.sha256(data).digest()])
    return {"id": 100, "lease": "test", "cache_keys": {str(version): digest}}


def fetch(source, version, folder, store):
    folder.mkdir()
    program = folder / "pbrain"
    program.write_bytes(b"test")
    program.chmod(0o755)
    store.count(downloads=1, received=3)
    return 3


@skipUnless(sys.platform == "linux", "Linux filesystem locking")
class CacheTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cache = cache.EngineCache(self.root)

    def load(self, version=1):
        with self.cache.package(job(version), version, fetch) as (folder, digest):
            self.assertEqual(digest, job(version)["cache_keys"][str(version)])
            self.assertEqual((folder / "pbrain").read_bytes(), b"test")
            return folder

    def test_private_root_required_and_missing_cache_recreated(self):
        self.root.chmod(0o755)
        with self.assertRaises(RuntimeError):
            cache.EngineCache(self.root)
        self.root.rmdir()
        self.cache.trim()
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.load()

    def test_parallel_slots_one_download_and_no_partial_reader(self):
        ctx = multiprocessing.get_context("fork")
        start = ctx.Barrier(6, timeout=10)
        ready = ctx.Barrier(6, timeout=10)

        def slow(*args):
            time.sleep(0.1)
            return fetch(*args)

        def slot():
            start.wait()
            with self.cache.package(job(), 1, slow) as (folder, digest):
                self.assertEqual(fingerprint(folder), digest)
                ready.wait()

        children = [ctx.Process(target=slot) for _ in range(6)]
        for child in children:
            child.start()
        for child in children:
            child.join(15)
            self.assertEqual(child.exitcode, 0)
        self.assertEqual(self.cache.counters[:], [5, 1, 1, 3, 15, 0, 0])
        with self.assertLogs("worker.cache") as logs:
            self.cache.report()
        self.assertIn("hit_rate=83.33% downloads=1 received_bytes=3 reused_bytes=15", logs.output[0])

    def test_killed_builder_and_cancelled_waiter(self):
        ctx = multiprocessing.get_context("fork")
        building = ctx.Event()

        def stall(*args):
            fetch(*args)
            building.set()
            time.sleep(30)

        def slot():
            with self.cache.package(job(), 1, stall):
                self.fail("Unfinished build was used")

        child = ctx.Process(target=slot)
        child.start()
        try:
            self.assertTrue(building.wait(5))
            self.cache.trim()
            self.assertTrue((self.root / "building-1").exists())
            cancelled = dict(job(), practice=True, cancelled=lambda: True)
            with self.assertRaises(TimeoutError), self.cache.package(cancelled, 1, fetch):
                self.fail("Cancelled waiter entered")
            self.load(2)
        finally:
            child.kill()
            child.join(5)
        self.load()
        self.assertFalse((self.root / "building-1").exists())
        self.assertEqual(self.cache.counters[2], 3)

    def test_restart_hashes_once_then_only_checks_metadata(self):
        original = self.load()
        self.assertEqual(original.stat().st_mode & 0o777, 0o555)
        self.assertEqual((original / "pbrain").stat().st_mode & 0o777, 0o555)
        os.utime(original.parent / "ready", (1, 1))
        self.cache = cache.EngineCache(self.root)
        with patch.object(cache, "fingerprint", wraps=fingerprint) as verify:
            self.assertEqual(self.load(), original)
            self.assertEqual(self.load(), original)
        verify.assert_called_once_with(original)
        self.assertEqual(self.cache.counters[:3], [2, 0, 0])

    def test_validation_promotes_only_on_success_and_tolerates_result_retry(self):
        candidate = dict(job(), versions=[1], cache_keys={"1": "timestamp"})
        with self.assertRaises(Fault), self.cache.package(candidate, 1, fetch):
            raise Fault("illegal")
        self.assertFalse(list(self.root.iterdir()))
        for _ in range(2):
            with self.cache.package(candidate, 1, fetch) as (_, digest):
                self.assertEqual(digest, job()["cache_keys"]["1"])
        self.load()
        self.assertEqual(self.cache.counters[:3], [1, 3, 3])
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_new_digest_never_aliases_a_pinned_release_or_a_different_version(self):
        with self.cache.package(job(), 1, fetch) as (first, _):
            other = self.load(2)
            self.assertNotEqual(first, other)
            with self.assertRaisesRegex(RuntimeError, "differs"), self.cache.package(job(data=b"new"), 1, fetch):
                self.fail("Wrong release was mounted")
            self.assertEqual(first, self.load())
            self.assertEqual(self.cache.counters[:3], [1, 3, 3])

    def test_legacy_release_is_keyed_by_creation_time(self):
        for key in ["old", "old", "new"]:
            with self.cache.package({"cache_keys": {"1": key}}, 1, fetch):
                pass
        self.assertEqual(self.cache.counters[:3], [1, 2, 2])

    def test_invalid_files_metadata_and_links_recover_without_following_them(self):
        folder = self.load()
        entry = folder / "pbrain"
        entry.chmod(0o755)
        entry.write_bytes(b"oops")
        entry.chmod(0o555)
        self.load()
        (folder.parent / "ready").write_bytes(b"broken")
        self.load()
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "outside"
            target.write_bytes(b"untouched")
            folder.chmod(0o755)
            entry.unlink()
            entry.symlink_to(target)
            self.load()
            cache.discard(folder.parent)
            folder.parent.symlink_to(tmp)
            self.load()
            self.assertEqual(target.read_bytes(), b"untouched")
        self.assertEqual(self.cache.counters[5], 4)

    def test_in_game_damage_invalidates_the_result_and_next_job_repairs(self):
        black = self.load()
        task = dict(job(), versions=[1, 2], black=1, opening=[[7, 7]])
        task["cache_keys"].update(job(2)["cache_keys"])

        def damage(*args):
            (black / "pbrain").chmod(0o444)
            return {"result": "white", "reason": "crash"}

        with (
            patch.object(main, "fetch", fetch),
            patch.object(main, "sandbox", return_value=nullcontext()),
            patch.object(main, "play", damage),
            self.assertRaises(ValueError),
        ):
            main.execute(task, self.cache, None, Mock())
        self.load()
        self.assertEqual(self.cache.counters[5], 1)

    def test_lru_preserves_pins_and_reclaims_after_release(self):
        with self.cache.package(job(), 1, fetch) as (pinned, _):
            older, newer = self.load(2), self.load(3)
            for i, path in enumerate((pinned, newer, older), 1):
                os.utime(path.parent, (i, i))
            self.load(3)
            self.cache.limit = 2 * 16384
            self.cache.trim()
            self.assertFalse(older.exists())
            self.assertTrue(newer.exists())
            self.cache.limit = 1
            self.cache.trim()
            self.assertTrue(pinned.exists())
            self.assertFalse(newer.exists())
        self.cache.trim()
        self.assertFalse(pinned.exists())
        self.assertEqual(self.cache.counters[6], 3)

    def test_low_disk_refuses_download_after_reclaiming_idle_entries(self):
        folder = self.load()
        with (
            patch.object(cache.shutil, "disk_usage", return_value=Mock(free=cache.RESERVE)),
            self.assertRaisesRegex(OSError, "Insufficient"),
        ):
            self.load(2)
        self.assertFalse(folder.exists())
        self.assertEqual(self.cache.counters[2], 1)

    def test_truncated_transfer_discards_staging_counts_partial_bytes_and_retries(self):
        response = BytesIO(b"bad")
        response.headers = {"Content-Length": "4"}
        with (
            patch.object(main, "request", return_value=response),
            self.assertRaisesRegex(OSError, "Truncated"),
            main.package(job(), 1, self.cache),
        ):
            self.fail("Truncated package was used")
        self.assertEqual(self.cache.counters[:4], [0, 1, 1, 3])
        self.assertFalse(list(self.root.iterdir()))
        self.load()

    def test_archive_error_for_a_cached_release_is_an_outage_in_practice(self):
        players = practice.Players(None, "test", Mock(side_effect=Fault("archive")))
        task = {"version": 1, "digest": job()["cache_keys"]["1"], "id": "seat", "moves": []}
        with patch.object(practice, "has_headroom", return_value=True), self.assertLogs("worker.practice"):
            self.assertEqual(players.execute(task), {"fault": "unavailable"})

    def test_practice_pins_match_package_until_sandbox_is_closed(self):
        folder = self.load()
        players = practice.Players(None, "test", lambda source, v: self.cache.package(source, v, fetch))
        task = {"version": 1, "digest": job()["cache_keys"]["1"], "id": "seat", "moves": []}
        brain = Mock(ms=1)
        brain.ask.side_effect = ["OK", "7,7"]
        with (
            patch.object(practice, "has_headroom", return_value=True),
            patch.object(practice, "sandbox", return_value=nullcontext(brain)) as spawn,
        ):
            self.assertEqual(players.turn(task)["point"], [7, 7])
            changed = dict(task, moves=[[7, 7], [7, 8]], digest="0" * 64)
            self.assertEqual(players.turn(changed), {"fault": "unavailable"})
            self.cache.limit = 1
            self.cache.trim()
            self.assertTrue(folder.exists())
            self.assertEqual(spawn.call_args.args[0], folder)
            players.release([])
            self.cache.trim()
            self.assertFalse(folder.exists())
        self.assertEqual(self.cache.counters[:3], [1, 1, 1])
