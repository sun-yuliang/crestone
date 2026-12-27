from copy import deepcopy
from unittest.mock import Mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from worker.gomoku import Fault, play

from .ladder import claim, record_history, settle, validate_record
from .models import Engine, Game, Job, Opening, Version
from .projects import GOMOKU
from .testing import activate, position, sample_game, seed_book


class ClockTests(SimpleTestCase):
    def test_startup_and_failed_attempt_are_billed_without_phantom_stones(self):
        opening = [[7, 7]]
        black, white = Mock(ms=0), Mock(ms=0)

        def replies(brain, values):
            def ask(_, *, report=None):
                brain.ms, reply = next(values)
                if isinstance(reply, Fault):
                    raise reply
                return reply

            return ask

        black.ask.side_effect = replies(black, iter([(5, "OK"), (21, "6,8")]))
        white.ask.side_effect = replies(white, iter([(8, "OK"), (17, "8,7"), (60000, Fault("timeout"))]))
        game = play(black, white, opening)
        self.assertEqual(game["moves"], [[8, 7, 17], [6, 8, 21]])
        self.assertEqual(game["result"], "black")
        record = validate_record(game, opening)
        self.assertEqual(record["fault_ms"], 59983)
        self.assertEqual(record["opening"], opening)
        self.assertEqual(record["size"], 15)
        self.assertEqual(record["rule"], "freestyle")
        self.assertIsNone(validate_record(dict(game, white_ms=59999), opening))

    def test_reject_inconsistent_traces(self):
        opening = [[0, 0], [1, 0], [3, 1]]
        game = sample_game(opening, "white")
        self.assertIsNotNone(validate_record(game, opening))
        for changes in [
            {"black_ms": 0},
            {"white_ms": 22},
            {"result": "black"},
            {"reason": "full"},
            {"started_ms": 3000},
            {"moves": None},
            {"moves": []},
            {"moves": game["moves"][:-1]},
            {"moves": game["moves"] + [[0, 9, 0]]},
        ]:
            with self.subTest(fields=changes.keys()):
                self.assertIsNone(validate_record({**game, **changes}, opening))
        for move in ([0, 0, 1], [15, 14, 1], [0, 14, True], [0, 14, -1], [0, 14], "x"):
            bad = deepcopy(game)
            bad["moves"][0] = move
            self.assertIsNone(validate_record(bad, opening))


class ReplayTests(TestCase):
    def setUp(self):
        self.a = activate("North")
        self.b = activate("South")
        seed_book(2)

    def report(self, job, black, outcome):
        data = {"black": black, "game": sample_game(job.opening.moves, outcome)}
        self.assertEqual(settle(job.pk, str(job.lease), data), 200)
        return Game.objects.get(job=job, black_id=black)

    def test_replay_is_private_until_both_legs_are_accepted(self):
        job = claim(1)
        old = {"result": "black", "reason": "five", "black_ms": 1, "white_ms": 1}
        self.assertEqual(settle(job.pk, str(job.lease), {"game": old, "black": self.a.pk}), 400)
        self.assertFalse(Game.objects.exists())
        game = self.report(job, self.a.pk, "white")
        path = f"/games/{game.pk}/"
        self.assertEqual(self.client.get(path).status_code, 404)
        self.report(claim(1), self.b.pk, "draw")
        page = self.client.get(path, {"q": "North", "page": 2, "profile": 999})
        self.assertContains(page, "连成五子")
        self.assertContains(page, 'class="piece"', count=12)
        self.assertEqual(page.context["points"][:3], job.opening.moves)
        self.assertEqual(page.context["moves"][-1], ([4, 14], 1))
        self.assertNotContains(page, job.opening_id)
        self.assertNotContains(page, "black_score")
        self.assertEqual(page.context["back"], "/games/?project=gomoku-freestyle&q=North&page=2")
        filtered = self.client.get(
            path,
            {"engine": self.a.engine_id, "version": self.a.pk, "opponent": "South", "result": "draw", "page": 2},
        )
        self.assertEqual(
            filtered.context["back"],
            f"/games/?project=gomoku-freestyle&engine={self.a.engine_id}"
            f"&version={self.a.pk}&opponent=South&result=draw&page=2",
        )
        self.assertEqual(self.client.get(path + "?project=unknown").status_code, 404)
        self.client.cookies["lang"] = "en"
        self.assertContains(self.client.get(path), "Five in a row")

    def test_history_uses_the_referee_clock_even_for_late_results(self):
        first = self.report(claim(1), self.a.pk, "draw")
        second = self.report(claim(1), self.b.pk, "white")
        self.assertLess(first.pk, second.pk)
        self.assertGreater(first.ended_at, second.ended_at)
        self.assertEqual(list(self.client.get("/games/").context["games"]), [first, second])

    def test_selected_engine_stays_left_and_version_is_scoped(self):
        self.report(claim(1), self.a.pk, "white")
        self.report(claim(1), self.b.pk, "draw")
        fresh = activate("North")
        self.report(claim(1), self.b.pk, "black")
        self.report(claim(1), fresh.pk, "black")
        page = self.client.get("/games/", {"q": "nor"})
        self.assertEqual(page.context["selected"].pk, self.a.engine_id)
        self.assertEqual(page.context["version"], fresh)
        self.assertEqual(page.context["games"].paginator.count, 2)
        self.assertContains(page, 'class="result-tag loss"', count=1)
        self.assertContains(page, 'class="result-tag win"', count=1)
        self.assertNotContains(page, 'class="result-tag draw"')
        query = {"engine": self.a.engine_id, "version": self.a.pk}
        page = self.client.get("/games/", query)
        self.assertEqual(page.context["games"].paginator.count, 2)
        self.assertContains(page, 'type="search"')
        self.assertContains(page, 'data-ms="222"')
        self.assertContains(page, 'class="replay-link"', count=2)
        self.assertNotContains(page, 'href="/engine/')
        self.assertContains(page, 'class="result-tag loss"', count=1)
        for pk in (self.b.pk, "broken", "9" * 40, Version.objects.create(engine=self.a.engine, status="crash").pk):
            self.assertEqual(self.client.get("/games/", {**query, "version": pk}).status_code, 404)
        self.assertEqual(self.client.get("/games/?version=1").status_code, 404)
        self.assertEqual(self.client.get("/games/?engine=-1").status_code, 404)

    def test_picker_pins_active_and_lists_every_accepted_release(self):
        versions = [self.a] + [activate("North") for _ in range(7)]
        Version.objects.create(engine=self.a.engine, status="crash")
        Version.objects.create(engine=self.a.engine, status="pending")
        Engine.objects.filter(pk=self.a.engine_id).update(active=versions[1])
        query = {"engine": self.a.engine_id}
        expected = [versions[1], *versions[:1:-1], self.a]
        for lang in ("zh", "en"):
            self.client.cookies["lang"] = lang
            page = self.client.get("/games/", {**query, "version": ""})
            self.assertEqual(page.context["version"], versions[1])
            self.assertEqual(page.context["versions"], expected)
            picker = page.content.decode().split('<select name="version"', 1)[1].split("</select>", 1)[0]
            self.assertEqual(picker.count("<option "), 8)
            self.assertContains(page, "参赛中 · v2" if lang == "zh" else "Active · v2")
            self.assertNotContains(page, "全部版本" if lang == "zh" else "All versions")
            self.assertContains(
                page, "仅统计双方当前版本" if lang == "zh" else "Rated games between current versions"
            )
            self.assertNotContains(page, "multiple")
            archive = self.client.get("/games/", {**query, "version": self.a.pk})
            self.assertEqual(archive.context["versions"], expected)
            self.assertContains(archive, f'<option value="{self.a.pk}" selected>')
            self.assertEqual(archive.context["version"], self.a)


class GameOpponentTests(TestCase):
    def pair(self, a, b, results, *, finished=True):
        opening = Opening.objects.create(project=GOMOKU, **position(Opening.objects.count()))
        first, second = sorted((a, b), key=lambda v: v.pk)
        job = Job.objects.create(
            first=first, second=second, opening=opening, finished=timezone.now() if finished else None
        )
        for i, result in enumerate(results):
            Game.objects.create(
                job=job,
                black=b if i else a,
                white=a if i else b,
                black_ms=100 + 100 * i,
                white_ms=50,
                result=result,
                reason="five",
            )
        if finished:
            job.refresh_from_db()
            record_history(job, job.game_set.all())

    def test_past_release_totals_include_all_actual_opponents_and_ignore_current_rank(self):
        old = activate("North")
        rivals = [activate(f"Rival {i}") for i in range(12)]
        for rival in rivals:
            self.pair(old, rival, ["black", "draw"])
        other_release = activate("Rival 1")
        self.pair(old, other_release, ["white", "black"])
        final = Engine.objects.get(pk=old.engine_id).rating
        current = activate("North")
        # A stale unfinished record must not enter the historical total.
        self.pair(old, rivals[0], ["white"], finished=False)
        self.pair(current, rivals[0], ["white", "black"])
        activate("Unplayed")
        Engine.objects.filter(pk=rivals[-1].engine_id).update(active=None)
        Engine.objects.filter(pk=old.engine_id).update(rating=1999)
        query = {"engine": old.engine_id, "version": old.pk}
        for lang, title in (("zh", "历史交手战绩"), ("en", "Head-to-head history")):
            self.client.cookies["lang"] = lang
            page = self.client.get("/games/", query)
            self.assertContains(page, title)
            self.assertContains(page, 'class="target-row"', count=1)
            self.assertContains(page, "Elo")
            rows = page.context["opponents"]
            self.assertCountEqual([r["engine"].pk for r in rows], [v.engine_id for v in rivals])
            self.assertEqual(rows[0]["engine"].name, "Rival 1")
            self.assertEqual(rows[0]["record"].games, 4)
            self.assertEqual(page.context["version"].elo, final)
            record = page.context["version"]
            self.assertEqual((record.wins, record.draws, record.losses), (12, 12, 2))
            self.assertEqual(record.rate, "69.2%")
            self.assertIsNone(record.step_ms)
            self.assertEqual(page.context["games"].paginator.count, record.games)
            filtered = self.client.get("/games/", {**query, "opponent": "rival 1"})
            self.assertEqual(filtered.context["games"].paginator.count, 4)
            self.assertEqual(filtered.context["version"].games, 26)
            self.assertEqual(filtered.context["stats"], {"wins": 1, "draws": 1, "losses": 2})
            retired = self.client.get("/games/", {**query, "opponent": "Rival 11"})
            self.assertEqual(retired.context["games"].paginator.count, 2)
            empty = self.client.get("/games/", {**query, "opponent": "Unplayed"})
            self.assertEqual(empty.context["games"].paginator.count, 0)
            self.assertEqual(empty.context["version"].games, 26)
        for scope in ("", "history"):
            page = self.client.get("/games/", {**query, "version": current.pk, "scope": scope})
            self.assertEqual(page.context["version"], current)
            self.assertTrue(page.context["current"])
            self.assertNotContains(page, "Include past opponent versions")
            self.assertEqual(len(page.context["opponents"]), 9)

    def test_past_release_without_games_still_has_one_empty_summary(self):
        old = activate("North")
        activate("North")
        page = self.client.get("/games/", {"engine": old.engine_id, "version": old.pk})
        self.assertContains(page, 'class="target-row"', count=1)
        self.assertFalse(page.context["opponents"])
        record = page.context["version"]
        self.assertEqual((record.games, record.rate, record.step_ms), (0, "—", None))

    def test_nearest_nine_keep_real_ranks_at_both_edges_and_in_large_ties(self):
        versions = [activate(f"Bot {i}") for i in range(13)]
        activate("Other", project="other")
        Engine.objects.create(name="Inactive")
        Engine.objects.filter(pk=versions[-1].engine_id).update(rating=1700)
        ranked = [versions[-1], *versions[:-1]]
        for i in range(13):
            response = self.client.get("/games/", {"engine": ranked[i].engine_id})
            window = response.context["opponents"]
            start = max(0, min(i - 4, len(ranked) - 10))
            indexes = [j for j in range(start, start + 10) if j != i]
            self.assertEqual(
                [(r["rank"], r["engine"].pk) for r in window], [(j + 1, ranked[j].engine_id) for j in indexes]
            )
            self.assertContains(response, 'class="target-row"', count=1)
            self.assertContains(response, "排名相邻的 9 位对手")
            self.assertIsNone(window[0]["record"].step_ms)
        self.pair(ranked[6], ranked[0], ["black", "white"])
        page = self.client.get("/games/", {"engine": ranked[6].engine_id, "opponent": "Bot 12"})
        self.assertEqual(page.context["games"].paginator.count, 2)
        self.assertFalse(any(row["record"].games for row in page.context["opponents"]))

    def test_rank_distance_and_unrounded_scores(self):
        ratings = [
            1900,
            1800,
            1700,
            1500.49,
            1500.1,
            1500,
            1499.99,
            1499.98,
            1499.97,
            1499.96,
            1499.95,
            1499.94,
            1499.93,
            1499.90,
        ]
        field = [activate(f"Bot {i}") for i in range(len(ratings))]
        for v, rating in zip(field, ratings, strict=True):
            Engine.objects.filter(pk=v.engine_id).update(rating=rating)
        target = field[5]
        self.pair(target, field[4], ["black", "white"])
        self.pair(target, field[13], ["white", "black"])
        page = self.client.get("/games/", {"engine": target.engine_id})
        rows = page.context["opponents"]
        self.assertEqual([row["rank"] for row in rows], [2, 3, 4, 5, 7, 8, 9, 10, 11])
        self.assertEqual(sum(row["record"].games for row in rows), 2)
        self.assertEqual(page.context["version"].games, 4)
        Engine.objects.filter(pk=field[3].engine_id).update(rating=1500.08)
        rows = self.client.get("/games/", {"engine": target.engine_id}).context["opponents"]
        self.assertEqual(rows[2]["engine"].pk, field[4].engine_id)

    def test_result_filters_from_selected_side_with_and_without_opponent(self):
        old = activate("North")
        a = activate("North")
        b = activate("South")
        c = activate("East")
        self.pair(old, b, ["black", "white"])
        self.pair(a, b, ["black", "white"])
        self.pair(a, c, ["white", "black"])
        self.pair(a, c, ["draw", "draw"])
        for result, rival in (("win", b), ("loss", c), ("draw", c)):
            query = {"engine": a.engine_id, "result": result}
            page = self.client.get("/games/", query)
            self.assertContains(page, f'<option value="{result}" selected>')
            self.assertEqual(page.context["games"].paginator.count, 2)
            self.assertEqual(page.context["version"].games, 6)
            filtered = self.client.get("/games/", {**query, "opponent": "South"})
            self.assertEqual(filtered.context["games"].paginator.count, 2 if rival == b else 0)
            past = self.client.get("/games/", {**query, "version": old.pk})
            self.assertEqual(past.context["games"].paginator.count, 2 if result == "win" else 0)
            self.assertEqual(past.context["version"].wins, 2)

    def test_opponent_filters_details_only_and_preserves_version_and_color(self):
        old = activate("North")
        a = activate("North")
        b = activate("South")
        c = activate("South Plus")
        self.pair(old, b, ["white", "black"])
        self.pair(a, b, ["black", "white"])
        self.pair(a, c, ["draw", "black"])
        self.pair(a, c, ["white"], finished=False)
        self.pair(b, c, ["white", "black"])
        query = {"engine": a.engine_id, "version": a.pk}
        page = self.client.get("/games/", {**query, "opponent": " sOuTh "})
        self.assertEqual(page.context["stats"], {"wins": 2, "draws": 0, "losses": 0})
        self.assertEqual(page.context["games"].paginator.count, 2)
        south, plus = page.context["opponents"]
        total = page.context["version"]
        self.assertEqual(south["record"].rate, "100.0%")
        self.assertEqual(plus["record"].losses, 1)
        self.assertEqual(total.rate, "62.5%")
        self.assertIsNone(total.step_ms)
        self.assertNotContains(page, "平均局时")
        self.assertNotContains(page, "本表合计")
        self.assertContains(page, "#history")
        self.assertRegex(page.content.decode(), r'href="[^"]*opponent=South\+Plus[^"]*"')
        partial = self.client.get("/games/", {**query, "opponent": "out"})
        self.assertEqual(partial.context["stats"], {"wins": 2, "draws": 1, "losses": 1})
        empty = self.client.get("/games/", {**query, "opponent": "North"})
        self.assertContains(empty, "没有符合条件的交手记录")
        self.assertEqual(empty.context["version"].games, 4)
        active = self.client.get("/games/", {"q": "nor", "opponent": "South"})
        self.assertEqual(active.context["stats"], {"wins": 2, "draws": 0, "losses": 0})
        self.assertEqual(active.context["version"].rate, "62.5%")
        past = self.client.get("/games/", {**query, "version": old.pk, "opponent": "South"})
        self.assertEqual(past.context["stats"], {"wins": 0, "draws": 0, "losses": 2})
