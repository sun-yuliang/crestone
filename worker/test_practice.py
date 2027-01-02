import time
from contextlib import contextmanager, nullcontext
from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from . import main, practice
from .gomoku import LIMIT, PLAY_CAPACITY, PLAY_MEMORY, PLAY_MS, PLAY_POOL, Fault, move
from .sandbox import Brain


class PracticeTests(TestCase):
    def test_repeated_stop_requests_do_not_restart_the_pool_during_cleanup(self):
        with (
            patch.object(practice.os, "sched_setaffinity", create=True),
            patch.object(practice.signal, "signal") as handler,
            patch.object(practice, "pool_group"),
            patch.object(practice.time, "sleep") as sleep,
            patch.object(practice, "serve") as serve,
            self.assertLogs(practice.logger, level="ERROR"),
        ):

            def interrupted(group, request, package, stopping):
                stop = handler.call_args.args[1]
                stop()
                stop()
                self.assertTrue(stopping())
                raise OSError("Interrupted sandbox cleanup")

            serve.side_effect = interrupted
            practice.run(0, None, None, None)
            serve.assert_called_once()
            sleep.assert_not_called()

    def test_short_transport_outage_retries_the_same_delivery(self):
        body = {"task": {"ticket": 8}, "result": {"point": [3, 5], "ms": 210}}
        request = Mock(side_effect=[TimeoutError(), BytesIO(b'{"keep": [], "job": null}')])
        with patch.object(practice.time, "sleep"):
            self.assertEqual(practice.heartbeat(request, "owner", body)["keep"], [])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])

    def test_reserved_slots(self):
        self.assertEqual(main.allocation(range(8)), (list(range(7)), 7))
        self.assertEqual(main.allocation(range(4)), (list(range(4)), None))
        self.assertEqual((PLAY_CAPACITY, PLAY_MEMORY, PLAY_POOL), (10, 128 << 20, 1280 << 20))

    def test_capacity_and_low_memory_block_new_sandboxes_even_on_cache_hits(self):
        players = practice.Players("group", "worker", Mock(return_value=nullcontext((None, None))))
        job = {"id": "key", "version": 13, "digest": "a" * 64, "moves": []}
        with patch.object(practice, "sandbox") as spawn:
            with patch.object(Path, "read_text", return_value="MemAvailable: 1179647 kB"):
                self.assertEqual(players.turn(job), {"fault": "busy"})
                players.package.assert_not_called()
            with patch.object(practice, "has_headroom", side_effect=[True, False]):
                self.assertEqual(players.turn(job), {"fault": "busy"})
            with patch.object(Path, "read_text", return_value="MemAvailable: 1179648 kB"):
                self.assertTrue(practice.has_headroom())
            players.seats = dict.fromkeys(range(10))
            self.assertEqual(players.turn(job), {"fault": "busy"})
            self.assertEqual(players.turn({"check": True, "version": 13}), {"fault": "busy"})
            spawn.assert_not_called()

    def test_turn_budget_never_inherits_queue_time_or_previous_search(self):
        brain = Mock(ms=999, used=49)
        brain.ask.side_effect = ["OK", "7,7", "7,8"]
        self.assertEqual(move(brain, {}, 0, True, {}, practice_memory=PLAY_MEMORY), (7, 7))
        self.assertEqual(brain.limit, PLAY_MS)
        self.assertEqual(brain.ask.call_args_list[0].args[0], "START 15")
        first = brain.ask.call_args_list[1].args[0].splitlines()
        self.assertIn("INFO max_memory 134217728", first)
        self.assertIn("INFO timeout_turn 1000", first)
        self.assertIn("INFO timeout_match 86400000", first)
        self.assertEqual(first[-2:], ["INFO time_left 86400000", "BEGIN"])
        brain.used = 123
        move(brain, {(7, 7): 0, (8, 8): 1}, 0, False, {}, practice_memory=PLAY_MEMORY)
        self.assertEqual(brain.used, 0)
        self.assertEqual(brain.ask.call_args.args[0], "INFO time_left 86400000\nTURN 8,8")
        formal = Mock(ms=120)
        formal.ask.side_effect = ["OK", "7,7"]
        move(formal, {}, 0, True)
        self.assertIn(f"INFO timeout_turn {LIMIT}", formal.ask.call_args.args[0])
        self.assertIn("INFO time_left 59880", formal.ask.call_args.args[0])
        self.assertIn("INFO max_memory 1073741824", formal.ask.call_args.args[0])

    def test_both_checks_are_independent_and_use_fresh_sandboxes(self):
        black, white = Mock(), Mock()
        black.ask.side_effect = ["OK", Fault("memory")]
        white.ask.side_effect = ["OK", "7,7"]
        with patch.object(practice, "sandbox", side_effect=[nullcontext(black), nullcontext(white)]) as spawn:
            checks = practice.compatibility("pack", "root")
        self.assertEqual(checks, {"BEGIN": "memory", "TURN": "illegal"})
        self.assertEqual([item.kwargs for item in spawn.call_args_list], [{"memory": 128 << 20}] * 2)
        self.assertTrue(white.ask.call_args.args[0].endswith("TURN 7,7"))

    def test_optional_infrastructure_failure_keeps_ladder_pass(self):
        with (
            patch.object(main, "package", return_value=nullcontext((None, "a" * 64))),
            patch.object(main, "sandbox", return_value=nullcontext()),
            patch.object(main, "validate") as regular,
            patch.object(practice, "compatibility", side_effect=OSError()),
            self.assertLogs("worker.main", level="ERROR"),
        ):
            result = main.execute({"versions": [10]}, None, None, None)
        self.assertEqual(regular.call_count, 3)
        self.assertEqual(result["status"], "passed")
        self.assertNotIn("play_check", result)

    def test_stream_bounded_public_counters_only(self):
        lines = b"DEBUG private\nMESSAGE depth 8-15 score 4 nodes 1.5k pv raw\nMESSAGE depth 10 nodes 2320\nMESSAGE WINRATE 55\n7,7\n"
        brain = Brain(None, None, None)
        for limit in (LIMIT, PLAY_MS):
            brain.limit, brain.pending = limit, lines
            report = {}
            self.assertEqual(brain.line(time.monotonic() + 1, report), "7,7")
            expected = {"winrate": 55}
            if limit == PLAY_MS:
                expected.update(depth=10, nodes=2320)
            self.assertEqual(report, expected)

    def test_only_current_seat_can_resume_and_release_all(self):
        players = practice.Players("group", "worker", Mock(return_value=nullcontext((None, None))))
        exits = []

        @contextmanager
        def fake(*args, **kwargs):
            brain = Mock(ms=20)
            brain.ask.side_effect = ["OK", "7,7", "8,8"]
            try:
                yield brain
            finally:
                exits.append(brain)

        job = {"id": "key", "version": 13, "moves": []}
        with (
            patch.object(practice, "has_headroom", return_value=True),
            patch.object(players, "load", return_value=nullcontext((None, None))),
            patch.object(practice, "sandbox", side_effect=fake) as create,
        ):
            self.assertEqual(players.turn(job)["point"], [7, 7])
            players.release(["key"])
            self.assertFalse(exits)
            job["moves"] = [[7, 7], [6, 6]]
            self.assertEqual(players.turn(job)["point"], [8, 8])
            self.assertEqual(create.call_count, 1)
            self.assertEqual(players.turn(job)["fault"], "unavailable")
            players.release([])
        self.assertEqual(len(exits), 1)
        self.assertFalse(players.seats)

    def test_new_seat_rebuilds_the_rewound_position(self):
        players = practice.Players("group", "worker", Mock(return_value=nullcontext((None, None))))
        brain = Mock(ms=8)
        brain.ask.side_effect = ["OK", "8,8"]
        job = {"id": "key.2", "version": 13, "moves": [[7, 7], [6, 7], [5, 7]]}
        with (
            patch.object(practice, "has_headroom", return_value=True),
            patch.object(players, "load", return_value=nullcontext((None, None))),
            patch.object(practice, "sandbox", return_value=nullcontext(brain)),
        ):
            self.assertEqual(players.turn(job)["point"], [8, 8])
            self.assertEqual(brain.ask.call_args_list[0].args[0], "START 15")
            self.assertTrue(brain.ask.call_args.args[0].endswith("BOARD\n7,7,2\n6,7,1\n5,7,2\nDONE"))
            players.release([])
