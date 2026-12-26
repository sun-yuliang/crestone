import os
import socket
import subprocess
from contextlib import contextmanager, nullcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from . import main, sandbox
from .gomoku import play
from .observe import Cancelled, SlotSignals, check_leases


class PacingTests(TestCase):
    def test_board_for_either_side_to_move(self):
        for length in (3, 4):
            with self.subTest(length=length):
                opening = [[7, 7], [8, 7], [6, 8], [9, 6]][:length]
                players = [Mock(ms=10), Mock(ms=20)]
                first = length % 2
                players[first].ask.side_effect = ["OK", "10,10"]
                players[1 - first].ask.side_effect = ["OK", "10,10"]
                result = play(*players, opening)
                self.assertEqual(result["reason"], "illegal")
                self.assertEqual(result["result"], ("black", "white")[first])
                for color, brain in enumerate(players):
                    command = brain.ask.call_args_list[-1].args[0]
                    self.assertIn("INFO rule 0", command)
                    stones = [f"{x},{y},{1 if n % 2 == color else 2}" for n, (x, y) in enumerate(opening)]
                    if color != first:
                        stones.append("10,10,2")
                    self.assertEqual(command.split("BOARD\n")[1].splitlines(), stones + ["DONE"])

    def test_second_leg_uses_reversed_sandboxes_and_same_position(self):
        job = {"versions": [17, 42], "black": 42, "opening": [[7, 7], [6, 8], [8, 7]]}
        with (
            patch.object(main, "download", side_effect=lambda job, v, root: v),
            patch.object(main, "sandbox", side_effect=lambda v, parent: nullcontext(v)),
            patch.object(main, "play", return_value={"result": "black"}) as play,
        ):
            result = main.execute(job, None, None, Mock())
        play.assert_called_once_with(42, 17, job["opening"])
        self.assertEqual(result, {"game": {"result": "black"}, "black": 42})

    def test_validated_package_failure_interrupts_match_without_a_result(self):
        with patch.object(main, "download", side_effect=main.Fault("archive")):
            with self.assertRaises(RuntimeError):
                main.execute({"versions": [1, 2], "black": 2}, None, None, Mock())
            self.assertEqual(main.execute({"versions": [1]}, None, None, Mock()), {"status": "archive"})

    def test_setup_failure_releases_descriptors_and_bundle(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        package = work / "files"
        package.mkdir()
        fds = []
        pipe = os.pipe

        def track_pipe():
            pair = pipe()
            fds.extend(pair)
            return pair

        with (
            patch.object(sandbox, "spec", return_value={}),
            patch.object(Path, "write_text"),
            patch.object(os, "pipe", track_pipe),
            patch.object(sandbox, "destroy") as destroy,
            patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("create", 15)),
            self.assertRaises(subprocess.TimeoutExpired),
            sandbox.sandbox(package, work),
        ):
            self.fail("Sandbox started")
        destroy.assert_called_once()
        self.assertEqual(list(work.iterdir()), [package])
        self.assertEqual(len(fds), 4)
        for fd in fds:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_extract_signals_and_timeouts_are_not_validation_failures(self):
        for failure in (subprocess.CompletedProcess([], -9), subprocess.TimeoutExpired("unpack", 50)):
            root = Path(self.enterContext(TemporaryDirectory()))
            response = BytesIO(b"data")
            response.headers = {"Content-Length": "4"}
            with (
                patch.object(main, "request", return_value=response),
                patch.object(os, "chown", create=True),
                patch.object(subprocess, "run", side_effect=[failure]),
                self.assertRaises(subprocess.SubprocessError),
            ):
                main.execute({"id": 1, "versions": [1], "lease": "test"}, root, None, None)

    def test_download_checks_content_against_validation_before_starting_match(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        response = BytesIO(b"data")
        response.headers = {"Content-Length": "4"}
        job = {"id": 1, "lease": "test", "cache_keys": {"1": "a" * 64}}
        with (
            patch.object(main, "request", return_value=response),
            patch.object(os, "chown", create=True),
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
            self.assertRaisesRegex(RuntimeError, "differs"),
        ):
            main.download(job, 1, root)

    def test_retry_result_without_replaying_or_reusing_a_revoked_lease(self):
        job = {"id": 1, "lease": "test"}
        data = {"refill": True}
        transient = HTTPError("", 503, "", {}, None)
        stale = HTTPError("", 409, "", {}, None)
        with patch.object(main, "time") as clock, patch.object(main, "request") as request:
            request.side_effect = [TimeoutError(), transient, nullcontext(Mock(status=204)), stale]
            self.assertIsNone(main.report_result(job, data))
            self.assertEqual(request.call_args_list, [call("/1/result/", data, "test")] * 3)
            self.assertEqual(clock.sleep.call_count, 2)
            with self.assertRaises(HTTPError):
                main.report_result(job, data)
            self.assertEqual(request.call_count, 4)

    def test_replaced_package_expires_between_pairs(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            for name in ("1", "2", "3"):
                (root / name).mkdir()
            main.discard_stale(root, {"1": "old", "2": "same", "3": "old"}, {"1": "new", "2": "same"})
            self.assertEqual(list(root.iterdir()), [root / "2"])

    def test_activation_notifies_idle_slots_and_interrupts_only_retired_versions(self):
        # Windows has no datagram socketpair. Deliver one notification at a time.
        with patch("worker.observe.socket.socketpair", return_value=socket.socketpair()):
            signals = SlotSignals()
        self.addCleanup(signals.reader.close)
        self.addCleanup(signals.writer.close)
        job = {"id": 1, "versions": [1, 2], "black": 1, "lease": "live", "opening": [[7, 7]]}
        signals.notify(0)
        self.assertTrue(signals.wait(None, 1))
        for stale in ("previous-lease", 3):
            signals.notify(stale)
            self.assertFalse(signals.wait(job, 0.01))
        signals.notify("live")
        with self.assertRaises(Cancelled):
            signals.wait(job, 1)
        closed = []

        @contextmanager
        def sandbox(player, parent):
            try:
                yield Mock(recv=signals.writer)
            finally:
                closed.append(player)

        def during_move(black, white, opening):
            response = Mock(status=200, headers={"X-Retired-Version": "2"})
            with patch.object(main, "request", return_value=nullcontext(response)):
                main.report_result({"id": 4, "lease": "validator"}, {"refill": False}, [signals])
            black.readable(5)
            self.fail("The retired match continued")

        with (
            patch.object(main, "download", side_effect=[1, 2]),
            patch.object(main, "sandbox", sandbox),
            patch.object(main, "play", during_move),
            self.assertRaises(Cancelled),
        ):
            main.execute(job, None, None, Mock(), signals)
        self.assertEqual(closed, [2, 1])

    def test_lease_checks_skip_idle_slots_and_use_the_original_token(self):
        idle, first, second = Mock(), Mock(), Mock()
        idle.lease.value = b""
        first.lease.value = b"first"
        second.lease.value = b"previous"

        def reply(*args, **kwargs):
            second.lease.value = b"refilled"
            return BytesIO(b'{"revoked":[1]}')

        send = Mock(side_effect=reply)
        check_leases([idle], send)
        send.assert_not_called()
        check_leases([idle, first, second], send)
        send.assert_called_once_with("/leases/", ["first", "previous"], timeout=2)
        second.notify.assert_called_once_with("previous")
        check_leases([first], Mock(side_effect=TimeoutError))
        first.notify.assert_not_called()

    def test_each_leg_is_paced_across_jobs(self):
        now = 0.0
        starts = []
        durations = iter([0.25, 0.25, 2.5, 0.25, 0.25, 0.25])

        def advance(seconds):
            nonlocal now
            now += seconds

        def play(*args):
            starts.append(now)
            advance(next(durations))

        job = {"versions": [1, 2], "opening": [[7, 7]]}
        with (
            patch.object(main, "time") as clock,
            patch.object(main, "download"),
            patch.object(main, "sandbox", return_value=nullcontext()),
            patch.object(main, "play", play),
        ):
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = advance
            pacer = main.GamePacer()
            for black in [1, 2] * 3:
                job["black"] = black
                main.execute(job, None, None, pacer)
        self.assertEqual(starts, [0, 1, 2, 4.5, 5.5, 6.5])
