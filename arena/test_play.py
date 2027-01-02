from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import close_old_connections, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from worker.gomoku import PLAY_CAPACITY, PLAY_PASSED

from . import play
from .ladder import claim, settle
from .models import Engine, Game, Job, PlayGame, PlayHost, RatingPoint, Version
from .play import DISCONNECT, IDLE, OFFLINE, RETAIN, seated, waiting
from .testing import activate, queue_update, seed_book, validation


def user(account=None):
    client = Client()
    client.force_login(account or User.objects.create_user("play-" + uuid4().hex))
    client.get("/play/")
    return client


def send(client, verb, **fields):
    if not hasattr(client, "play_tab"):
        client.play_tab = str(uuid4())
    return client.post(
        "/play/action/", {"action": verb, "tab": client.play_tab, **fields}, content_type="application/json"
    )


def available():
    candidate = activate("Engine")
    candidate.play_check = PLAY_PASSED
    candidate.save(update_fields=["play_check"])
    return candidate


@override_settings(WORKER_TOKEN="test")
class PlayTests(TestCase):
    def setUp(self):
        self.enterContext(patch("arena.similarity.enqueue"))
        self.version = available()
        self.engine = self.version.engine
        self.headers = {"Authorization": "Bearer test", "X-Lease": str(uuid4())}
        self.player = user()
        self.pulse(ready=True)

    def pulse(self, **body):
        response = self.client.post(
            "/queue/play/poll/", body, content_type="application/json", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def start(self, client=None, human=0, **extra):
        return send(client or self.player, "start", engine=self.engine.pk, human=human, **extra).json()

    def move(self, game, point):
        return send(
            self.player, "move", id=game["id"], ply=len(game["moves"]), revision=game["revision"], point=point
        ).json()

    def undo(self, game):
        return send(self.player, "undo", id=game["id"], ply=len(game["moves"]), revision=game["revision"]).json()

    def test_entering_as_black_takes_a_seat_but_no_cpu_until_first_move(self):
        game = self.start()
        self.assertEqual((game["state"], game["seated"]), ("human", True))
        self.assertEqual(seated().count(), 1)
        self.assertIsNone(self.pulse(ready=True)["job"])
        self.assertEqual(self.move(game, [7, 7])["state"], "queued")
        self.assertEqual(self.pulse(ready=True)["job"]["moves"], [[7, 7]])

    def test_deltas_follow_the_committed_prefix_and_invalidate_after_undo(self):
        game = self.start()
        base = {"id": game["id"], "revision": 0, "scope": game["scope"], "since": 0, "stamp": game["stamp"]}
        quiet = send(self.player, "state", **base)
        self.assertEqual((quiet.status_code, quiet.content), (204, b""))
        self.assertIn("no-store", quiet["Cache-Control"])
        step = send(self.player, "move", ply=0, point=[7, 7], **base).json()
        self.assertEqual((step["since"], step["moves"]), (0, [[7, 7, None]]))
        task = self.pulse(ready=True)["job"]
        self.pulse(task=task, progress={"nodes": 900, "say": "Hi"})
        base.update(since=1, stamp=step["stamp"])
        thinking = send(self.player, "state", **base).json()
        self.assertEqual(thinking["moves"], [])
        self.assertEqual(thinking["reports"]["2"], {"nodes": 900, "say": "Hi"})
        base.update(stamp=thinking["stamp"])
        self.assertEqual(send(self.player, "state", **base).status_code, 204)
        self.pulse(task=task, result={"point": [6, 7], "ms": 9, "report": {"say": "OK"}})
        reply = send(self.player, "state", **base).json()
        self.assertEqual(reply["moves"], [[6, 7, 9]])
        self.assertEqual(reply["reports"], {"2": {"say": "OK"}})
        base.update(since=2, stamp=reply["stamp"])
        with self.settings(MUTED_ENGINES={"*"}):
            full = send(self.player, "state", **base).json()
            self.assertNotIn("since", full)
            self.assertEqual(full["reports"], {})
            self.assertEqual(len(full["moves"]), 2)
        send(self.player, "undo", id=game["id"], revision=0, ply=2)
        reset = send(self.player, "state", **base).json()
        self.assertNotIn("since", reset)
        self.assertEqual((reset["revision"], reset["moves"]), (1, []))

    def test_combined_result_and_dispatch_survives_a_lost_reply(self):
        first, second = self.start(human=1), self.start(user(), human=1)
        job = self.pulse(ready=True)["job"]
        self.assertEqual(job["id"], first["id"])
        body = {"task": job, "result": {"point": [7, 7], "ms": 5}, "ready": True}
        next_job = self.pulse(**body)["job"]
        self.assertEqual(next_job["id"], second["id"])
        self.assertEqual(self.pulse(**body)["job"], next_job)
        self.assertEqual(len(self.state(first)["moves"]), 1)

    def test_setup_turn_and_undo_boundary_for_both_sides(self):
        for points in ([[7, 7]], [[7, 7], [6, 7]]):
            for human in (0, 1):
                with self.subTest(points=points, human=human):
                    game = self.start(human=human, setup=points)
                    self.assertEqual(game["setup_count"], len(points))
                    self.assertEqual(self.undo(game)["error"], "stale")
                    if len(points) % 2 != human:
                        task = self.pulse(ready=True)["job"]
                        self.assertEqual(task["moves"], points)
                        self.pulse(task=task, result={"point": [5, 5], "ms": 5})
                        game = self.state(game)
                    self.assertEqual(game["state"], "human")
                    self.assertEqual(self.undo(game)["error"], "stale")
                    response = self.undo(self.move(game, [2, 2]))
                    self.assertEqual(response["moves"], game["moves"])
                    fresh = self.start(id=game["id"], revision=response["revision"])
                    self.assertEqual((fresh["moves"], fresh["setup_count"]), ([], 0))
                    send(self.player, "end", id=fresh["id"])

    def toggle_edit(self, game):
        action = "cancel_edit" if game["editing"] else "edit"
        return send(self.player, action, id=game["id"], revision=game["revision"]).json()

    def test_edit_in_flight_cancels_worker_and_can_restore_turn(self):
        before = self.move(self.start(), [7, 7])
        task = self.pulse(ready=True)["job"]
        self.pulse(task=task, progress={"winrate": 72})
        draft = self.toggle_edit(before)
        self.assertTrue(draft["editing"] and draft["seated"])
        self.assertEqual(draft["id"], before["id"])
        self.assertEqual(self.move(draft, [7, 8])["error"], "stale")
        self.assertEqual(self.undo(draft)["error"], "stale")
        self.assertEqual(self.pulse(task=task, result={"point": [6, 6], "ms": 80})["keep"], [])
        self.assertIsNone(self.pulse(ready=True)["job"])
        self.assertEqual(self.state(draft)["moves"], before["moves"])
        restored = self.toggle_edit(draft)
        self.assertEqual((restored["editing"], restored["state"]), (False, "queued"))
        new = self.pulse(ready=True)["job"]
        self.assertNotEqual(task["id"], new["id"])
        self.assertEqual(new["moves"], [[7, 7]])
        self.pulse(task=new, result={"point": [7, 8], "ms": 60, "report": {"winrate": 55}})
        original = self.state(restored)
        same = self.toggle_edit(self.toggle_edit(original))
        self.assertEqual((same["moves"], same["reports"]), (original["moves"], original["reports"]))
        self.assertEqual(self.undo(same)["moves"], [])

    @patch("arena.play.PLAY_CAPACITY", 1)
    def test_edit_while_waiting_and_seated_preserves_priority(self):
        other = user()
        first = self.start(other)
        waiting_game = self.start(human=1)
        draft = self.toggle_edit(waiting_game)
        self.assertEqual(draft["state"], "waiting")
        self.start(user())
        send(other, "end", id=first["id"])
        self.assertTrue(self.state(draft)["seated"])
        self.assertIsNone(self.pulse(ready=True)["job"])
        points = [[6, 7], [7, 7], [8, 7]]
        applied = self.start(id=draft["id"], revision=draft["revision"], setup=points)
        self.assertEqual((applied["id"], applied["state"], applied["editing"]), (draft["id"], "queued", False))
        self.assertEqual(self.pulse(ready=True)["job"]["moves"], points)
        self.assertEqual(waiting().count(), 1)

    @patch("arena.play.PLAY_CAPACITY", 1)
    def test_edit_cannot_override_idle_seat_policy(self):
        draft = self.toggle_edit(self.start(human=1))
        PlayGame.objects.filter(pk=draft["id"]).update(last_play=timezone.now() - IDLE)
        self.assertTrue(self.start(user())["seated"])
        paused = self.state(draft)
        self.assertTrue(paused["editing"])
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(self.toggle_edit(paused)["state"], "waiting")

    def test_invalid_setup_never_takes_or_resets_a_seat(self):
        won = [[x, y] for x in range(5) for y in (1, 2)]
        for points in (None, {}, [1], [[1]], [[False, 2]], [[15, 0]], [[2, 3]] * 2, won[:-1], won):
            with self.subTest(points=points):
                self.assertEqual(self.start(setup=points)["error"], "illegal_setup")
                self.assertFalse(PlayGame.objects.exists())
        game = self.start(human=1)
        task = self.pulse(ready=True)["job"]
        self.assertEqual(self.start(id=game["id"], setup=won)["error"], "illegal_setup")
        self.assertEqual(self.pulse(ready=True)["job"], task)

    @patch("arena.play.PLAY_CAPACITY", 1)
    def test_setup_stays_in_queue_until_admitted(self):
        client = user()
        first = self.start(client)
        points = [[7, 7], [7, 8], [8, 8]]
        game = self.start(setup=points)
        self.assertEqual(game["state"], "waiting")
        self.assertIsNone(self.pulse(ready=True)["job"])
        send(client, "end", id=first["id"])
        self.assertEqual(self.pulse(ready=True)["job"]["moves"], points)

    def test_repeated_worker_delivery_preserves_order_and_never_duplicates_moves(self):
        game = self.start(human=1)
        other = self.start(user(), human=1)
        first = self.pulse(ready=True)["job"]
        self.assertEqual(self.pulse(ready=True)["job"], first)
        self.pulse(task=first, progress={"depth": 4})
        self.assertIsNone(self.pulse(ready=True)["job"])
        for _ in range(2):
            self.pulse(task=first, result={"point": [7, 7], "ms": 42})
        self.assertEqual(self.state(game)["moves"], [[7, 7, 42]])
        self.assertEqual(self.pulse(ready=True)["job"]["id"], other["id"])

    def test_end_and_switch_while_thinking_ignore_late_replies(self):
        other = activate("Alternate")
        other.play_check = PLAY_PASSED
        other.save(update_fields=["play_check"])
        game = self.move(self.start(), [7, 7])
        pending = self.pulse(ready=True)["job"]
        self.pulse(task=pending, progress={"winrate": 72})
        ended = send(self.player, "end", id=game["id"]).json()
        self.assertEqual((ended["state"], ended["reason"]), ("done", "end"))
        self.assertEqual(ended["moves"], game["moves"])
        self.assertEqual(ended["reports"], {})
        self.assertNotIn(game["id"], self.pulse(task=pending, result={"point": [8, 7], "ms": 1})["keep"])
        self.assertEqual(self.state(game)["moves"], game["moves"])
        new = send(self.player, "start", engine=other.engine_id, human=1).json()
        old_task = self.pulse(ready=True)["job"]
        self.assertEqual(old_task["version"], other.pk)
        replacement = self.start(id=new["id"], human=1)
        self.pulse(task=old_task, result={"point": [7, 7], "ms": 4})
        self.assertEqual(self.state(replacement)["moves"], [])
        self.assertEqual(self.pulse(ready=True)["job"]["version"], self.version.pk)
        self.assertFalse(Game.objects.exists() or Job.objects.exists())

    def test_switch_joins_tail_behind_another_waiting_player(self):
        other = activate("Alternate")
        other.play_check = PLAY_PASSED
        other.save(update_fields=["play_check"])
        for human in (0, 1):
            with self.subTest(human=human):
                current = self.start(human=1)
                waiting_player = user()
                waiting = self.start(waiting_player, human=1)
                self.assertEqual(waiting["ahead"], 1)
                switched = send(self.player, "start", engine=other.engine_id, human=human, id=current["id"]).json()
                if not human:
                    switched = self.move(switched, [6, 6])
                self.assertEqual(switched["ahead"], 1)
                self.assertEqual(self.state(current)["state"], "done")
                first = self.pulse(ready=True)["job"]
                self.assertEqual(first["id"], waiting["id"])
                self.pulse(task=first, result={"point": [7, 7], "ms": 7})
                second = self.pulse(ready=True)["job"]
                self.assertEqual(second["id"], switched["id"])
                self.assertEqual(second["version"], other.pk)
                self.assertGreater(second["ticket"], first["ticket"])
                send(self.player, "end", id=switched["id"])
                send(waiting_player, "end", id=waiting["id"])

    def test_undo_drops_pending_turns_and_rejects_stale_writes(self):
        game = self.start()
        self.assertEqual(self.undo(game)["error"], "stale")
        pending = self.move(game, [0, 0])
        reset = self.undo(pending)
        self.assertEqual(reset["moves"], [])
        self.assertIsNone(self.pulse(ready=True)["job"])
        self.assertEqual(self.move(game, [1, 1])["error"], "stale")
        pending = self.move(reset, [7, 7])
        task = self.pulse(ready=True)["job"]
        self.pulse(task=task, progress={"say": "Hi", "winrate": 42})
        self.assertEqual(send(user(), "undo", id=pending["id"], ply=1, revision=1).status_code, 404)
        reset = self.undo(pending)
        self.assertEqual((reset["state"], reset["reports"]), ("human", {}))
        self.move(reset, [6, 6])
        reply = self.pulse(task=task, result={"point": [5, 5], "ms": 99})
        self.assertNotIn(task["id"], reply["keep"])
        self.assertEqual(self.state(reset)["moves"], [[6, 6, None]])
        self.assertEqual(self.undo(pending)["error"], "stale")
        self.assertEqual(self.pulse(ready=True)["job"]["moves"], [[6, 6]])

    def test_undo_preserves_black_opening_and_estimates_when_playing_white(self):
        game = self.start(human=1)
        for x in range(3):
            task = self.pulse(ready=True)["job"]
            self.pulse(task=task, result={"point": [x, 0], "ms": 20, "report": {"winrate": x + 50}})
            game = self.state(game)
            if x < 2:
                pending = self.move(game, [x, 1])
        # The response landed before the undo reached the server.
        game = self.undo(pending)
        self.assertEqual(len(game["moves"]), 3)
        self.assertEqual(game["reports"], {"1": {"winrate": 50}, "3": {"winrate": 51}})
        game = self.undo(game)
        self.assertEqual(game["moves"], [[0, 0, 20]])
        self.assertEqual(self.undo(game)["error"], "stale")
        self.move(game, [7, 7])
        self.assertEqual(self.pulse(ready=True)["job"]["moves"], [[0, 0], [7, 7]])

    def test_undo_after_win_keeps_seat_without_reopening_resignation(self):
        game = self.start()
        for x in range(4):
            self.move(game, [x, 0])
            self.pulse(task=self.pulse(ready=True)["job"], result={"point": [x, 1], "ms": 4})
            game = self.state(game)
        won = self.move(game, [4, 0])
        self.assertEqual(won["reason"], "five")
        game = self.undo(won)
        self.assertEqual((game["state"], len(game["moves"]), game["reason"]), ("human", 8, ""))
        send(self.player, "resign", id=game["id"])
        self.assertEqual(self.undo(game)["error"], "expired")
        self.assertFalse(Game.objects.exists())

    def state(self, game):
        return send(self.player, "state", id=game["id"]).json()

    def test_login_and_exclusive_control_across_devices(self):
        account = User.objects.create_user("OneAccount")
        one, two = user(account), user(account)
        target = f"/play/?engine={self.engine.pk}"
        self.assertRedirects(Client().get(target), "/login/?next=/play/%3Fengine%3D" + str(self.engine.pk))
        for verb in ("start", "state", "resume", "move", "undo", "end", "leave"):
            self.assertEqual(send(Client(), verb, engine=self.engine.pk, human=0).status_code, 403)
        self.assertFalse(PlayGame.objects.exists())
        game = self.start(one, human=1)
        self.assertEqual(self.start(two)["error"], "busy")
        self.assertEqual(send(two, "resume", takeover=True).json()["id"], game["id"])
        self.assertEqual(send(one, "leave", id=game["id"]).json()["error"], "transferred")
        one.post("/logout/")
        self.assertEqual(seated().count(), 1)
        two.post("/logout/")
        self.assertEqual(seated().count(), 0)

    def test_access_version_and_empty_board(self):
        seed_book(1)
        challenge = f'href="/play/?project={self.engine.project}&amp;engine={self.engine.pk}"'
        self.assertContains(self.player.get("/"), challenge)
        page = self.player.get(f"/play/?engine={self.engine.pk}")
        self.assertContains(page, "Engine")
        self.assertNotContains(page, "opening")
        self.assertNotContains(page, self.version.fingerprint)
        self.assertNotContains(page, 'class="piece"')
        self.assertEqual(send(Client(), "start").status_code, 403)
        self.assertEqual(self.client.post("/queue/play/poll/").status_code, 403)
        self.assertEqual(
            self.client.get(f"/queue/play/package/{self.version.pk}/", headers=self.headers).status_code, 403
        )
        other = Client(enforce_csrf_checks=True)
        other.force_login(User.objects.create_user("CSRF"))
        other.get("/play/")
        self.assertEqual(send(other, "start").status_code, 403)
        game = self.start()
        self.assertEqual((game["moves"], game["state"]), ([], "human"))
        self.assertEqual(send(user(), "resign", id=game["id"]).status_code, 404)
        self.assertEqual(self.start()["error"], "busy")
        self.assertEqual(send(self.player, "resume").json()["id"], game["id"])
        self.assertNotIn("opening", self.pulse(ready=True))
        activate("Engine")
        self.assertNotContains(self.player.get("/"), challenge)
        self.assertEqual(self.start(id=game["id"])["error"], "unsupported")
        self.assertEqual(self.state(game)["reason"], "retired")

    def test_fifo_requeue_moderation_and_stale_results(self):
        first = self.start()
        other = user()
        second = self.start(other, human=1)
        first = self.move(first, [7, 7])
        self.assertEqual(first["ahead"], 1)
        job = self.pulse(ready=True)["job"]
        self.assertEqual((job["id"], job["moves"]), (second["id"], []))
        self.assertEqual(self.state(first)["ahead"], 1)
        self.pulse(task=job, result={"point": [3, 3], "ms": 12})
        send(other, "move", id=second["id"], point=[6, 6], ply=1)
        self.assertEqual(send(other, "state", id=second["id"]).json()["ahead"], 1)
        turn = self.pulse(ready=True)["job"]
        self.assertEqual(turn["moves"], [[7, 7]])
        self.pulse(task=job, result={"point": [9, 9], "ms": 40})
        self.assertEqual(self.state(first)["state"], "loading")
        info = {"say_cn": "好险", "say": "Hi", "winrate": 0, "depth": 8, "nodes": 1000, "debug": "private"}
        self.pulse(task=turn, progress=info)
        state = self.state(first)
        self.assertEqual(state["state"], "thinking")
        expected = {"say": "好险", "winrate": 0, "depth": 8, "nodes": 1000}
        self.assertEqual(state["reports"]["2"], expected)
        self.pulse(task=turn, result={"point": [6, 6], "ms": 1000, "report": info})
        state = self.state(first)
        self.assertEqual(state["state"], "human")
        self.assertEqual(state["reports"]["2"], expected)
        self.player.cookies["lang"] = "en"
        self.assertEqual(self.state(first)["reports"]["2"]["say"], "Hi")
        with self.settings(MUTED_ENGINES={"*"}):
            self.assertNotIn("say", self.state(first)["reports"]["2"])
        self.assertEqual(self.pulse(ready=True)["job"]["id"], second["id"])

    def test_invalid_and_duplicate_moves_win_and_no_ladder_writes(self):
        before = list(RatingPoint.objects.values())
        game = self.start()
        for point in (None, [True, 0], [0.0, 0], [0], [15, 0], [-1, 2]):
            self.assertEqual(self.move(game, point)["error"], "illegal")
        for x in range(4):
            self.assertEqual(self.move(game, [x, 3])["state"], "queued")
            self.assertEqual(self.move(game, [x, 4])["error"], "stale")
            turn = self.pulse(ready=True)["job"]
            self.pulse(task=turn, result={"point": [x, 4], "ms": 3})
            self.assertEqual(self.move(game, [5, 2])["error"], "stale")
            game = self.state(game)
            self.assertEqual(self.move(game, [x, 4])["error"], "illegal")
        self.assertEqual(self.move(game, [4, 3])["reason"], "five")
        self.assertEqual(self.pulse(ready=True)["keep"], [])
        self.assertEqual(list(RatingPoint.objects.values()), before)
        self.assertFalse(Job.objects.exists() or Game.objects.exists())
        self.assertEqual(Engine.objects.get().games, 0)
        self.assertEqual(Version.objects.get().games, 0)

    def test_engine_victory_and_bad_output(self):
        game = self.start(human=1)
        for x in range(5):
            self.pulse(task=self.pulse(ready=True)["job"], result={"point": [x, 3], "ms": 9})
            game = self.state(game)
            if x < 4:
                self.move(game, [x, 0])
        self.assertEqual(game["reason"], "five")
        self.assertTrue(game["seated"])
        send(self.player, "end", id=game["id"])
        for response, expected in [
            ({"point": [16, 0], "ms": 4}, "illegal"),
            ({"point": [0, 0], "ms": 1001}, "unavailable"),
            ({"fault": "memory"}, "memory"),
            ({"fault": "timeout"}, "timeout"),
            ({"fault": "crash"}, "crash"),
            ({"fault": "protocol"}, "protocol"),
            ({"fault": "unavailable"}, "unavailable"),
            ({"fault": "busy"}, "busy"),
        ]:
            game = self.start(human=1)
            self.pulse(task=self.pulse(ready=True)["job"], result=response)
            self.assertEqual(self.state(game)["reason"], expected)
            self.assertEqual(self.state(game)["moves"], [])

    def test_seat_order_independent_of_restarts_colors_and_turn_queue(self):
        self.assertEqual(PLAY_CAPACITY, 10)
        alternate = activate("Alternate")
        alternate.play_check = PLAY_PASSED
        alternate.save(update_fields=["play_check"])
        game = self.start(human=1)
        job = self.pulse(ready=True)["job"]
        for _ in range(PLAY_CAPACITY - 1):
            self.assertTrue(self.start(user())["seated"])
        a, b = user(), user()
        first, second = self.start(a), self.start(b)
        self.assertEqual([first["seat_ahead"], second["seat_ahead"]], [0, 1])
        self.assertEqual(self.start(a, human=1, id=first["id"])["seat_ahead"], 0)
        self.assertEqual(self.start(a, id=first["id"])["seat_ahead"], 0)
        self.assertEqual(send(a, "move", id=first["id"], revision=2, ply=0, point=[1, 1]).json()["error"], "stale")
        restarted = self.start(id=game["id"])
        self.assertEqual(restarted["id"], game["id"])
        self.assertTrue(restarted["seated"])
        self.pulse(task=job, result={"point": [7, 7], "ms": 1})
        self.assertEqual(self.state(restarted)["moves"], [])
        self.assertEqual(waiting().count(), 2)
        self.assertIsNone(self.pulse(ready=True)["job"])
        switched = send(self.player, "start", id=game["id"], engine=alternate.engine_id, human=1).json()
        self.assertEqual((switched["state"], switched["seat_ahead"]), ("waiting", 1))
        self.assertTrue(send(a, "state", id=first["id"]).json()["seated"])
        self.assertEqual(send(b, "state", id=second["id"]).json()["seat_ahead"], 0)
        self.assertIsNone(self.pulse(ready=True)["job"])
        send(b, "end", id=second["id"])
        send(a, "leave", id=first["id"])
        self.assertEqual(self.state(switched)["state"], "queued")
        self.assertEqual(self.pulse(ready=True)["job"]["version"], alternate.pk)
        self.assertEqual(seated().count(), 10)

    def test_five_minutes_alone_does_not_reclaim_the_engine(self):
        self.assertEqual(IDLE, timedelta(minutes=5))
        game = self.start()
        self.move(game, [7, 7])
        self.pulse(task=self.pulse(ready=True)["job"], result={"point": [8, 7], "ms": 1, "report": {"winrate": 30}})
        game = self.state(game)
        PlayGame.objects.filter(pk=game["id"]).update(last_play=timezone.now() - IDLE + timedelta(seconds=10))
        self.assertTrue(self.state(game)["seated"])
        PlayGame.objects.filter(pk=game["id"]).update(last_play=timezone.now() - IDLE)
        self.assertIn(game["id"], self.pulse(ready=True)["keep"])
        self.assertTrue(self.state(game)["idle"])
        for _ in range(9):
            self.start(user())
        self.assertIn(game["id"], self.pulse(ready=True)["keep"])
        newcomer = user()
        new_game = self.start(newcomer)
        self.assertTrue(new_game["seated"])
        self.assertNotIn(game["id"], self.pulse(ready=True)["keep"])
        paused = self.state(game)
        self.assertEqual((paused["state"], paused["seated"]), ("paused", False))
        self.assertEqual(paused["moves"], game["moves"])
        self.assertEqual(paused["reports"], game["reports"])
        self.assertEqual(self.move(paused, [7, 7])["error"], "illegal")
        self.assertEqual(seated().count(), 10)
        send(newcomer, "end", id=new_game["id"])
        resumed = self.move(paused, [9, 7])
        self.assertEqual(resumed["state"], "queued")
        job = self.pulse(ready=True)["job"]
        self.assertNotEqual(job["id"], game["id"])
        self.assertEqual(job["moves"], [[7, 7], [8, 7], [9, 7]])

    def test_cancelling_waiter_or_vacating_a_seat_does_not_displace_idle_player(self):
        for who in ("waiter", "player"):
            with self.subTest(who=who):
                PlayGame.objects.all().delete()
                game = self.start()
                for _ in range(8):
                    self.start(user())
                player, waiter = user(), user()
                current = self.start(player)
                queued = self.start(waiter)
                self.assertEqual(queued["state"], "waiting")
                PlayGame.objects.filter(pk=game["id"]).update(last_play=timezone.now() - IDLE)
                if who == "waiter":
                    send(waiter, "end", id=queued["id"])
                else:
                    send(player, "leave", id=current["id"])
                    self.assertTrue(send(waiter, "state", id=queued["id"]).json()["seated"])
                self.assertTrue(self.state(game)["seated"])
                self.assertEqual(seated().count(), 10)

    def test_same_browser_needs_explicit_handoff_and_old_tab_cannot_cancel(self):
        a, b = str(uuid4()), str(uuid4())
        game = self.start(tab=a)
        self.assertEqual(self.start(tab=b)["error"], "busy")
        self.assertEqual(send(self.player, "resume", tab=b).json()["error"], "busy")
        self.assertEqual(send(self.player, "resume", tab=b, takeover=True).json()["id"], game["id"])
        for action in ("leave", "end", "move", "state", "undo"):
            response = send(self.player, action, tab=a, id=game["id"], point=[2, 2], ply=0)
            self.assertEqual(response.json()["error"], "transferred")
        self.assertEqual(self.start(tab=a, id=game["id"])["error"], "transferred")
        current = send(self.player, "state", tab=b, id=game["id"]).json()
        self.assertTrue(current["seated"])
        self.assertEqual(current["moves"], [])
        self.assertEqual(PlayGame.objects.count(), 1)

    def test_throttled_background_heartbeat_and_old_leave_after_restart(self):
        tab = str(uuid4())
        game = self.start(tab=tab)
        send(self.player, "state", id=game["id"], tab=tab, hidden=True)
        PlayGame.objects.update(seen=timezone.now() - timedelta(seconds=65))
        self.assertIn(game["id"], self.pulse(ready=True)["keep"])
        new = self.start(tab=tab, id=game["id"], human=1)
        send(self.player, "leave", id=game["id"], tab=tab, revision=0)
        self.assertEqual(send(self.player, "state", tab=tab, id=new["id"]).json()["state"], "queued")
        PlayGame.objects.update(seen=timezone.now() - DISCONNECT)
        self.assertEqual(self.pulse(ready=True)["keep"], [])

    def test_idle_priority_evicts_only_the_longest_idle_eligible_seats(self):
        games = [self.start(user()) for _ in range(10)]
        now = timezone.now()
        for index, minutes in enumerate((6, 4, 12, 9)):
            PlayGame.objects.filter(pk=games[index]["id"]).update(last_play=now - timedelta(minutes=minutes))
        self.assertEqual(len(self.pulse(ready=True)["keep"]), 10)
        for count, index in enumerate((2, 3, 0), 1):
            incoming = self.start(user())
            self.assertTrue(incoming["seated"])
            self.assertEqual(PlayGame.objects.get(pk=games[index]["id"]).state, "paused")
            self.assertEqual(PlayGame.objects.filter(state="paused").count(), count)
            self.assertEqual(seated().count(), 10)
        self.assertEqual(self.start(user())["state"], "waiting")
        self.assertEqual(PlayGame.objects.get(pk=games[1]["id"]).state, "human")

    def test_move_after_idle_preserves_warm_sandbox_if_no_waiters(self):
        game = self.start()
        self.move(game, [7, 7])
        first = self.pulse(ready=True)["job"]
        self.pulse(task=first, result={"point": [6, 7], "ms": 80})
        PlayGame.objects.update(last_play=timezone.now() - timedelta(minutes=14))
        game = self.state(game)
        self.assertTrue(game["idle"])
        self.assertFalse(self.move(game, [5, 7])["idle"])
        next_turn = self.pulse(ready=True)["job"]
        self.assertEqual(next_turn["id"], first["id"])
        self.assertGreater(next_turn["ticket"], first["ticket"])

    def test_waking_into_full_pool_preserves_pending_move_in_fifo_order(self):
        game = self.start()
        for _ in range(9):
            self.start(user())
        a, b = user(), user()
        first = self.start(a)
        next_game = self.start(b, human=1)
        PlayGame.objects.filter(pk=game["id"]).update(last_play=timezone.now() - IDLE)
        wake = self.move(game, [4, 4])
        self.assertEqual((wake["state"], wake["seat_ahead"], wake["moves"]), ("waiting", 1, [[4, 4, None]]))
        self.assertFalse(wake["seated"])
        self.assertEqual(self.move(game, [5, 5])["error"], "stale")
        self.assertIsNone(self.pulse(ready=True)["job"])
        send(a, "end", id=first["id"])
        self.assertEqual(self.pulse(ready=True)["job"]["id"], next_game["id"])
        send(b, "end", id=next_game["id"])
        task = self.pulse(ready=True)["job"]
        self.assertEqual(task["moves"], [[4, 4]])
        self.assertEqual(seated().count(), 10)

    def test_restart_and_heartbeat_do_not_extend_nonplaying_seat(self):
        game = self.start()
        past = timezone.now() - timedelta(minutes=4)
        PlayGame.objects.filter(pk=game["id"]).update(last_play=past)
        self.start(human=1, id=game["id"])
        self.assertEqual(PlayGame.objects.get().last_play, past)
        self.pulse(task=self.pulse(ready=True)["job"], result={"point": [7, 7], "ms": 1})
        self.assertEqual(PlayGame.objects.get().last_play, past)

    def test_disconnected_seat_and_expired_history_are_released(self):
        game = self.start()
        PlayGame.objects.filter(pk=game["id"]).update(seen=timezone.now() - DISCONNECT)
        self.assertEqual(self.state(game)["reason"], "disconnected")
        PlayGame.objects.all().update(changed=timezone.now() - RETAIN)
        self.pulse(ready=True)
        self.assertFalse(PlayGame.objects.exists())

    def test_memory_failure_retains_history_and_frees_a_seat_without_retries(self):
        game = self.start()
        self.move(game, [7, 7])
        first = self.pulse(ready=True)["job"]
        self.pulse(task=first, result={"point": [6, 7], "ms": 50, "report": {"winrate": 42}})
        pending = self.move(self.state(game), [8, 8])
        task = self.pulse(ready=True)["job"]
        self.pulse(task=task, progress={"winrate": 99, "say": "Hi"})
        self.assertEqual(self.pulse(task=task, result={"fault": "memory"})["keep"], [])
        self.assertIsNone(self.pulse(ready=True)["job"])
        ended = self.state(game)
        self.assertEqual((ended["state"], ended["reason"]), ("done", "memory"))
        self.assertEqual(ended["moves"], pending["moves"])
        self.assertEqual(ended["reports"], {"2": {"winrate": 42}})
        self.assertFalse(Job.objects.exists() or Game.objects.exists())
        self.assertEqual(self.start()["moves"], [])

    def test_worker_ownership_expiry_maintenance_and_leave(self):
        bad = self.headers | {"X-Lease": str(uuid4())}
        response = self.client.post("/queue/play/poll/", {}, content_type="application/json", headers=bad)
        self.assertEqual(response.status_code, 409)
        game = self.start()
        self.assertEqual(
            self.player.post(
                "/play/action/", {"action": "leave", "id": game["id"], "tab": self.player.play_tab}
            ).json()["reason"],
            "leave",
        )
        game = self.start()
        PlayHost.objects.update(heartbeat=timezone.now() - OFFLINE)
        self.assertEqual(self.start(user())["error"], "offline")
        self.assertEqual(self.state(game)["reason"], "offline")
        self.pulse(ready=True)
        with patch("arena.play.settings.QUEUE_DRAIN_FILE") as flag:
            flag.is_file.return_value = True
            self.assertEqual(self.start()["error"], "offline")
            self.assertIsNone(self.pulse(ready=True)["job"])

    def test_independent_submission_check_and_backfill(self):
        for checks in ({"BEGIN": "passed", "TURN": "timeout"}, {"BEGIN": True}, PLAY_PASSED):
            candidate = queue_update(self.version)
            job = claim(0)
            data = validation(job) | {"play_check": checks}
            self.assertEqual(settle(job.pk, str(job.lease), data), 200)
            candidate.refresh_from_db()
            self.assertEqual(candidate.status, "passed")
            self.assertEqual(candidate.playable, checks == PLAY_PASSED)
            self.version = candidate
        self.version.play_check = None
        self.version.save(update_fields=["play_check"])
        job = self.pulse(ready=True)["job"]
        self.assertEqual(job["version"], self.version.pk)
        self.assertTrue(job["check"])
        self.pulse(task=job, result={"play_check": PLAY_PASSED})
        self.assertIsNone(self.pulse(ready=True)["job"])
        self.assertIn("id", self.start())

    def test_backfill_retries_outages_and_discards_retired_checks(self):
        first = activate("New")
        second = activate("Next")
        self.assertEqual(self.start(release=self.version.pk + 1)["error"], "unsupported")
        job = self.pulse(ready=True)["job"]
        self.assertEqual(job["version"], first.pk)
        self.pulse(task=job, result={"fault": "unavailable"})
        first.refresh_from_db()
        self.assertIsNone(first.play_check)
        self.assertIsNotNone(first.play_retry_after)
        job = self.pulse(ready=True)["job"]
        self.assertEqual(job["version"], second.pk)
        replacement = activate("Next")
        self.pulse(task=job, result={"play_check": PLAY_PASSED})
        second.refresh_from_db()
        self.assertIsNone(second.play_check)
        self.assertEqual(self.pulse(ready=True)["job"]["version"], replacement.pk)

    def test_full_board_draw_no_ladder_record(self):
        game = self.start()
        cells = [[(x, y) for x in range(15) for y in range(15) if (x + y // 2) % 2 == c] for c in (0, 1)]
        last = cells[0].pop()
        moves = [
            [*point, None if side == 0 else 1]
            for pair in zip(*cells, strict=True)
            for side, point in enumerate(pair)
        ]
        PlayGame.objects.filter(pk=game["id"]).update(moves=moves)
        draw = self.move(self.state(game), list(last))
        self.assertEqual((len(draw["moves"]), draw["reason"]), (225, "full"))
        self.assertFalse(Game.objects.exists())

    def test_public_reports_never_expose_arbitrary_engine_text(self):
        game = self.start(human=1)
        task = self.pulse(ready=True)["job"]
        info = {
            "say": "https://example.org",
            "say_cn": "<script>",
            "winrate": True,
            "nodes": 10**13,
            "depth": -1,
            "debug": "raw",
        }
        self.pulse(task=task, progress=info)
        self.assertEqual(self.state(game)["reports"], {})
        self.pulse(task=task, result={"point": [7, 7], "ms": 5, "report": info})
        self.assertEqual(self.state(game)["reports"], {})


@skipUnlessDBFeature("has_select_for_update")
class AdmissionRaceTests(TransactionTestCase):
    @override_settings(WORKER_TOKEN="test")
    def test_notifications_release_locks_and_deliver_only_committed_moves(self):
        with patch("arena.similarity.enqueue"):
            version = available()
        worker = Client()
        headers = {"Authorization": "Bearer test", "X-Lease": str(uuid4())}

        def pulse(**body):
            return worker.post("/queue/play/poll/", body, content_type="application/json", headers=headers).json()

        pulse(ready=True)
        player = user()
        game = send(player, "start", engine=version.engine_id, human=0).json()
        ready = Event()
        original = play.notified

        def listen(timeout):
            self.assertFalse(connections["default"].in_atomic_block)
            ready.set()
            return original(timeout)

        def wait_for(call):
            try:
                return call()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(play, "notified", listen):
            future = pool.submit(wait_for, lambda: pulse(ready=True, wait=True))
            self.assertTrue(ready.wait(5))
            send(player, "move", id=game["id"], revision=0, ply=0, point=[7, 7])
            task = future.result(timeout=5)["job"]
            self.assertEqual(task["moves"], [[7, 7]])
            current = send(player, "state", id=game["id"]).json()
            ready.clear()
            fields = {k: current[k] for k in ("id", "stamp", "scope", "revision")}
            future = pool.submit(wait_for, lambda: send(player, "state", since=1, wait=True, **fields))
            self.assertTrue(ready.wait(5))
            pulse(task=task, result={"point": [6, 7], "ms": 11})
            self.assertEqual(future.result(timeout=5).json()["moves"], [[6, 7, 11]])

    def test_same_account_parallel_devices_only_get_one_entry(self):
        with patch("arena.similarity.enqueue"):
            version = available()
        PlayHost.objects.create(pk=1, worker=uuid4(), heartbeat=timezone.now())
        account = User.objects.create_user("parallel")
        clients = [user(account) for _ in range(8)]
        gate = Barrier(len(clients), timeout=15)

        def start(client):
            close_old_connections()
            try:
                gate.wait()
                return send(client, "start", engine=version.engine_id, human=1).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            results = list(pool.map(start, clients))
        self.assertEqual(results.count(200), 1)
        self.assertEqual(results.count(409), len(clients) - 1)
        self.assertEqual(PlayGame.objects.filter(owner=account).count(), 1)

    def test_parallel_clients_cannot_overbook_or_share_tickets(self):
        with patch("arena.similarity.enqueue"):
            version = available()
        PlayHost.objects.create(pk=1, worker=uuid4(), heartbeat=timezone.now())
        count = PLAY_CAPACITY + 4
        clients = [user() for _ in range(count)]
        gate = Barrier(count, timeout=15)

        def submit(client):
            close_old_connections()
            try:
                gate.wait()
                return send(client, "start", engine=version.engine_id, human=1).json()["state"]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(submit, clients))
        self.assertEqual(results.count("queued"), PLAY_CAPACITY)
        self.assertEqual(results.count("waiting"), 4)
        self.assertEqual(sorted(seated().values_list("ticket", flat=True)), list(range(1, PLAY_CAPACITY + 1)))
