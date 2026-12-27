from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .ladder import claim, settle, update_ratings
from .matching import estimate
from .models import Engine, Game, Job, Opening, RatingPoint, Version
from .testing import activate, queue_update, sample_game, seed_book, validation


class EngineIdentityTests(TestCase):
    def test_only_the_three_cresto_tiers_are_official(self):
        names = ("cresto-hard", "cresto-medium", "cresto-easy", "Flint", "Jade")
        versions = {name: activate(name) for name in names}
        official = {name for name, v in versions.items() if v.engine.is_official}
        self.assertEqual(official, {"cresto-hard", "cresto-medium", "cresto-easy"})
        for name, v in versions.items():
            if name in official:
                self.assertIsNone(v.label)
                self.assertIsNone(v.submitted_by_id)
            else:
                self.assertEqual(v.label, "v1")
                self.assertEqual(v.submitted_by.user_id, v.engine.owner_id)
                self.assertFalse(v.engine.owner.is_active)
                self.assertFalse(v.engine.owner.has_usable_password())

        for lang, badge in (("zh", "官方"), ("en", "Official")):
            self.client.cookies["lang"] = lang
            page = self.client.get("/")
            self.assertContains(page, f'<span class="official">{badge}</span>', count=3)
            self.assertContains(page, 'class="by-owner"', count=2)
            for name in ("Flint", "Jade"):
                engine = versions[name].engine
                self.assertContains(page, f'href="/author/{engine.owner_id}/"')
                detail = self.client.get(f"/engine/{engine.pk}/", follow=True)
                self.assertRedirects(detail, f"/games/?project={engine.project}&engine={engine.pk}")
                self.assertContains(detail, f'href="/author/{engine.owner_id}/"')
                self.assertContains(detail, engine.owner.github.login)
                self.assertContains(detail, "Nearby opponents" if lang == "en" else "与相邻对手的战绩")
                self.assertNotContains(page, 'href="/engine/')

    def test_official_submission_times_are_absent_even_on_historical_pages(self):
        first = activate("cresto-hard")
        rival = activate("cresto-easy")
        seed_book(1)
        for black in (first, rival):
            job = claim(1)
            result = {"black": black.pk, "game": sample_game(job.opening.moves, "black")}
            self.assertEqual(settle(job.pk, str(job.lease), result), 200)
        game = Game.objects.first()
        second = activate("cresto-hard")
        current = activate("cresto-hard")
        path = f"/games/?engine={first.engine_id}"
        for lang in ("zh", "en"):
            self.client.cookies["lang"] = lang
            for url in ("/", path, f"{path}&version={first.pk}", "/similarity/", f"/games/{game.pk}/"):
                page = self.client.get(url)
                self.assertNotContains(page, "data-release")
                self.assertNotContains(page, "data-relative")
                for release in (first, rival, second, current):
                    self.assertNotContains(page, release.created.isoformat())
                if url == f"/games/{game.pk}/":
                    self.assertContains(page, game.ended_at.isoformat())
            past = self.client.get(f"{path}&version={first.pk}")
            self.assertNotContains(past, 'class="version-picker"')
            self.assertNotContains(past, 'id="release-points"')
            self.assertNotContains(past, 'class="edition"')
            self.assertContains(past, f'&amp;version={second.pk}">cresto-hard</a>')
            for release in (first, rival, second, current):
                self.assertEqual(release.display_label, "")
                self.assertNotContains(past, f">#{release.pk}<")
            self.assertEqual(past.context["games"].paginator.count, 2)

    def test_unplayed_version_has_no_record_or_move_time(self):
        version = activate("Drift", author="river")
        page = self.client.get("/games/", {"engine": version.engine_id})
        self.assertEqual(page.context["games"].paginator.count, 0)
        record = page.context["version"]
        self.assertEqual(record.games, 0)
        self.assertEqual(record.rate, "—")
        self.assertIsNone(record.step_ms)

    def test_entry_points_search_and_retired_player(self):
        user = User.objects.create_user(username="new-player")
        self.client.force_login(user)
        self.assertContains(self.client.get("/games/"), "我的战绩")
        self.assertContains(self.client.get("/games/?all=1"), "黑方在左")
        old = activate("Summit", author="winter")
        latest = activate("Summit")
        owner = old.engine.owner
        owner.is_active = True
        owner.save()
        self.client.force_login(owner)
        self.assertEqual(self.client.get("/games/").context["version"], latest)
        self.assertContains(self.client.get("/games/?all=1"), "黑方在左")
        Engine.objects.filter(pk=old.engine_id).update(active=None)
        Version.objects.create(engine=old.engine, status="crash")
        page = self.client.get("/games/")
        self.assertFalse(page.context["current"])
        self.assertEqual(page.context["version"], latest)
        self.client.logout()
        self.assertContains(self.client.get("/games/"), "黑方在左")
        for query in ({"q": "@winter"}, {"q": "summit"}, {"engine": old.engine_id}):
            self.assertEqual(self.client.get("/games/", query).context["version"], latest)
        self.assertEqual(self.client.get(f"/engine/{old.engine_id}/", follow=True).context["version"], latest)

    def test_player_versions_keep_the_same_owner(self):
        for name in ("Jade", "Flint"):
            old = activate(name)
            new = activate(name)
            self.assertEqual(new.submitted_by_id, old.submitted_by_id)
            self.assertEqual(new.engine.owner_id, old.engine.owner_id)
            self.assertEqual((old.label, new.label), ("v1", "v2"))
            page = self.client.get("/games/", {"engine": old.engine_id})
            self.assertEqual(page.context["versions"], [new, old])
            self.assertEqual(page.context["version"], new)


class StandingsTests(TestCase):
    def setUp(self):
        self.a = activate("cresto-hard")
        self.b = activate("Jade", author="iris")
        self.c = activate("Flint", author="ash")
        seed_book(4)
        self.book = list(Opening.objects.order_by("id"))

    def reserve(self, a, b, index=0):
        first, second = sorted((a, b), key=lambda v: v.pk)
        return Job.objects.create(first=first, second=second, opening=self.book[index])

    def leg(self, black, result, black_cost=10, white_cost=20):
        job = claim(1)
        game = sample_game(job.opening.moves, result)
        game["black_ms"] *= black_cost
        game["white_ms"] *= white_cost
        for i, move in enumerate(game["moves"]):
            move[2] = white_cost if i % 2 == 0 else black_cost
        self.assertEqual(settle(job.pk, str(job.lease), {"black": black.pk, "game": game}), 200)
        return job.game_set.get(black=black)

    def replace(self, old):
        new = queue_update(old)
        check = claim(0)
        self.assertEqual(settle(check.pk, str(check.lease), validation(check)), 200)
        return Version.objects.select_related("engine").get(pk=new.pk)

    def test_rating_curve_freezes_final_and_backfill_preserves_real_samples(self):
        self.reserve(self.a, self.b)
        self.leg(self.a, "black")
        self.assertFalse(RatingPoint.objects.exists())
        self.leg(self.b, "white")
        first = Engine.objects.get(pk=self.a.engine_id).rating
        self.assertEqual(self.a.ratings.get(games=2).rating, first)
        self.reserve(self.a, self.b, 1)
        self.leg(self.a, "draw")
        self.leg(self.b, "draw")
        self.reserve(self.b, self.c)
        self.leg(self.b, "black")
        self.leg(self.c, "white")
        final = Engine.objects.get(pk=self.a.engine_id).rating
        self.assertNotEqual(first, final)
        new = self.replace(self.a)
        self.assertEqual(self.a.ratings.get(games=4).rating, final)
        query = {"engine": self.a.engine_id}
        current = self.client.get("/games/", query)
        self.assertEqual(current.context["curve"], [(0, 1500)])
        self.assertEqual(
            current.context["trend"],
            [[self.a.display_label, round(final), self.a.pk], [new.display_label, 1500, new.pk]],
        )
        self.assertEqual(current.context["version"].delta, 1500 - round(final))
        query["version"] = self.a.pk
        expected = [(0, 1500), (2, round(first)), (4, round(final))]
        self.assertEqual(self.client.get("/games/", query).context["curve"], expected)
        self.a.ratings.all().delete()
        call_command("backfill_ratings", dry_run=True, stdout=StringIO())
        self.assertFalse(self.a.ratings.exists())
        for _ in range(2):
            call_command("backfill_ratings", stdout=StringIO())
            page = self.client.get("/games/", query)
            self.assertEqual(page.context["curve"], expected)
            self.assertTrue(page.context["rebuilt"])
            self.assertFalse(self.b.ratings.filter(reconstructed=True).exists())
            self.assertEqual(self.a.ratings.count(), 2)

    def test_replacement_preserves_completed_first_leg_only_in_history(self):
        self.reserve(self.a, self.b)
        self.leg(self.a, "black", 110, 32)
        self.leg(self.b, "white", 54, 120)
        self.reserve(self.b, self.c)
        self.leg(self.b, "black", 70, 20)
        self.leg(self.c, "white", 50, 90)
        self.reserve(self.a, self.b, 1)
        self.leg(self.a, "white")
        old = Engine.objects.get(pk=self.a.engine_id)
        prior = old.rating
        self.assertNotEqual(prior, 1500)
        self.assertEqual(self.client.get("/").context["total"], 4)

        # Hold the opponent fixed for the archive assertions below.
        def versus_b(ratings, *_):
            return self.b.pk, max(ratings)

        with patch("arena.ladder.choose_pair", side_effect=versus_b):
            new = self.replace(self.a)
        self.assertEqual(new.engine.match_prior, estimate(prior, old.match_prior, old.games))
        self.assertEqual(new.engine.rating, 1500)
        self.assertEqual(new.engine.games, 0)
        self.assertIsNone(new.engine.step_ms)
        self.assertFalse(Job.objects.filter(finished=None, first=self.a).exists())
        page = self.client.get("/")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page.context["total"], 2)
        b, a, c = page.context["engines"]
        self.assertEqual([b.pk, a.pk, c.pk], [self.b.engine_id, self.a.engine_id, self.c.engine_id])
        self.assertEqual((b.wins, b.draws, b.losses, b.rate), (2, 0, 0, "100.0%"))
        self.assertEqual((b.step_ms, c.step_ms, a.step_ms), (80, 33, None))
        self.assertEqual(self.client.get(f"/author/{b.owner_id}/").context["engines"][0].games, 2)
        self.assertEqual(b.active.games, 5)
        self.a.refresh_from_db()
        self.assertEqual(self.a.games, 3)
        archived = self.client.get("/games/", {"engine": a.pk, "version": self.a.pk})
        summary = archived.context["version"]
        self.assertEqual(summary.games, 3)
        self.assertEqual(archived.context["curve"][-1], (3, round(prior)))
        self.assertEqual(summary.elo, prior)
        self.assertEqual((summary.wins, summary.losses), (2, 1))
        self.assertEqual(summary.step_ms, round((5 * 110 + 5 * 120 + 4 * 10) / 14))
        self.assertEqual(self.client.get("/games/").context["games"].paginator.count, 5)
        for filters, count in (
            ({"engine": b.pk}, 5),
            ({"engine": b.pk, "version": b.active_id}, 5),
            ({"engine": b.pk, "version": b.active_id, "scope": "history"}, 5),
            ({"engine": b.pk, "version": "current"}, 5),
            ({"engine": b.pk, "version": "current", "opponent": a.name}, 3),
            ({"engine": a.pk}, 0),
            ({"engine": a.pk, "version": self.a.pk}, 3),
            ({"engine": a.pk, "version": new.pk}, 0),
        ):
            with self.subTest(filters=filters):
                response = self.client.get("/games/", filters)
                self.assertEqual(response.context["games"].paginator.count, count)
                self.assertContains(response, "#history")
        dispatched = Job.objects.get(finished=None)
        self.assertEqual(dispatched.second_id, new.pk)
        rival = dispatched.first
        self.leg(rival, "white")
        self.leg(new, "black")
        self.assertEqual(self.client.get("/").context["total"], 4)
        self.assertEqual(Engine.objects.get(pk=rival.engine_id).games, 4)
        self.assertEqual(Engine.objects.get(pk=a.pk).games, 2)
        self.assertEqual(self.replace(rival).label, "v2")
        self.assertEqual(self.client.get("/").context["total"], 0)
        self.assertFalse(Engine.objects.exclude(rating=1500).exists())

    def test_official_results_and_replays_keep_only_user_version_numbers(self):
        self.reserve(self.a, self.b)
        game = self.leg(self.a, "black")
        self.leg(self.b, "white")
        for lang, badge in (("zh", "官方"), ("en", "Official")):
            self.client.cookies["lang"] = lang
            page = self.client.get("/games/", {"engine": self.b.engine_id, "against": self.a.pk})
            self.assertContains(page, f'<span class="official">{badge}</span>')
            self.assertNotContains(page, 'class="pin"')
            self.assertContains(page, 'value="cresto-hard"')
            self.assertContains(page, 'id="release-points"')
            self.assertContains(page, 'class="version-picker"')
            self.assertContains(page, 'class="edition"', count=2)
            self.assertContains(page, ">v1</a>")
            self.assertNotContains(page, f">#{self.a.pk}<")
            replay = self.client.get(f"/games/{game.pk}/")
            score = replay.content.decode().split('class="card replay-score"')[1]
            self.assertNotIn(f"<small>#{self.a.pk}</small>", score)
            self.assertContains(replay, "<small>v1</small>")

    def test_nearby_uses_only_current_opponents_even_with_legacy_scope(self):
        self.reserve(self.a, self.b)
        self.leg(self.a, "white")
        self.leg(self.b, "draw")
        new = self.replace(self.b)
        self.reserve(self.a, new)
        self.leg(self.a, "black")
        self.leg(new, "draw")

        def opponent(filters, name):
            page = self.client.get("/games/", filters)
            self.assertNotContains(page, "包含对手历史版本")
            self.assertNotContains(page, 'name="scope"')
            self.assertEqual(page.context["games"].paginator.count, 4)
            return next(row for row in page.context["opponents"] if row["engine"].name == name)

        for filters in (
            {"engine": self.a.engine_id},
            {"q": self.a.engine.name},
            {"engine": self.a.engine_id, "version": self.a.pk},
            {"engine": self.a.engine_id, "scope": "history", "opponent": "Jade"},
        ):
            current = opponent(filters, "Jade")
            self.assertEqual(current["engine"].active, new)
            self.assertEqual((current["record"].games, current["record"].rate), (2, "75.0%"))
        past = self.client.get("/games/", {"engine": self.b.engine_id, "version": self.b.pk})
        record = past.context["version"]
        self.assertEqual((record.games, record.rate), (2, "75.0%"))
        self.assertEqual([r["engine"].name for r in past.context["opponents"]], [self.a.engine.name])
        pinned = self.client.get("/games/", {"engine": self.a.engine_id, "opponent": "Jade", "against": new.pk})
        self.assertEqual(pinned.context["games"].paginator.count, 2)
        self.assertEqual(pinned.context["stats"], {"wins": 1, "draws": 1, "losses": 0})
        self.assertNotContains(pinned, 'class="pin"')
        cleared = self.client.get("/games/", {"engine": self.a.engine_id, "opponent": "", "against": new.pk})
        self.assertIsNone(cleared.context["against"])
        self.assertIsNone(cleared.context["stats"])
        self.assertEqual(cleared.context["games"].paginator.count, 4)

    def test_average_uses_own_clock_and_actual_stones_across_colors_opponents_and_draws(self):
        self.reserve(self.a, self.b)
        black = self.leg(self.a, "white", 120, 701)
        self.assertEqual((black.black_moves, black.white_moves), (4, 5))
        self.leg(self.b, "draw", 45, 10)
        self.reserve(self.a, self.c)
        self.leg(self.a, "black", 550, 75)
        self.leg(self.c, "white", 25, 200)
        a = Engine.objects.get(pk=self.a.engine_id)
        self.assertEqual((a.clock_ms, a.move_count), (480 + 1110 + 2750 + 1000, 4 + 111 + 5 + 5))
        self.assertEqual(a.step_ms, 43)
        self.assertEqual(a.active.step_ms, a.step_ms)
        page = self.client.get("/games/", {"engine": a.pk, "opponent": "Jade", "version": "current"})
        rows = {r["engine"].name: r["record"] for r in page.context["opponents"]}
        self.assertEqual(
            (rows["Jade"].step_ms, rows["Flint"].step_ms, page.context["version"].step_ms), (14, 375, 43)
        )
        self.assertContains(page, 'data-ms="3985"')
        self.assertContains(page, 'data-ms="120"')
        self.assertContains(page, 'data-ms="701"')
        self.assertContains(page, f'name="version" value="{a.active_id}"')
        self.assertNotContains(page, 'data-ms="3505"')
        replay = self.client.get(f"/games/{black.pk}/")
        self.assertContains(replay, "平均步时", count=2)
        self.assertContains(replay, 'data-ms="3985"')

    def test_zero_moves_even_openings_and_legacy_rows(self):
        job = self.reserve(self.a, self.b)
        job.finished = timezone.now()
        job.save()
        Game.objects.create(
            job=job,
            black=self.a,
            white=self.b,
            black_ms=60000,
            white_ms=0,
            reason="timeout",
            result="white",
            record={"opening": [], "moves": []},
        )
        game = Game.objects.create(
            job=job,
            black=self.b,
            white=self.a,
            black_ms=80,
            white_ms=30,
            reason="timeout",
            result="white",
            record={"opening": [[7, 7], [6, 6]], "moves": [[2, 2, 80]]},
        )
        self.assertEqual((game.black_moves, game.white_moves), (1, 0))
        old = self.reserve(self.a, self.b, 1)
        old.finished = timezone.now()
        old.save()
        for black, white in ((self.a, self.b), (self.b, self.a)):
            Game.objects.create(
                job=old, black=black, white=white, black_ms=350, white_ms=970, reason="five", result="black"
            )
        update_ratings(list(Engine.objects.all()))
        self.assertIsNone(Engine.objects.get(pk=self.a.engine_id).step_ms)
        self.assertEqual(Engine.objects.get(pk=self.b.engine_id).step_ms, 80)
        self.assertEqual(self.client.get("/").context["total"], 4)

    def test_rebuild_skips_pending_and_retired_games(self):
        self.reserve(self.a, self.b)
        self.leg(self.a, "white")
        self.leg(self.b, "black")
        self.replace(self.a)
        self.reserve(self.b, self.c)
        self.leg(self.b, "white")
        self.leg(self.c, "black")
        self.reserve(self.b, self.c, 1)
        pending = self.leg(self.b, "draw")
        expected_rating = Engine.objects.get(pk=self.b.engine_id).rating
        Engine.objects.update(rating=1200)
        update_ratings(list(Engine.objects.all()))
        pending.refresh_from_db()
        self.assertEqual(pending.black_moves, 111)
        b = Engine.objects.get(pk=self.b.engine_id)
        self.assertEqual(b.rating, expected_rating)
        self.assertEqual((b.games, b.losses, b.move_count, b.clock_ms), (2, 2, 9, 140))
        self.assertEqual((b.active.games, b.active.move_count, b.active.clock_ms), (4, 19, 290))
        self.leg(self.c, "draw")
        b.refresh_from_db()
        self.assertEqual((b.games, b.active.games), (4, 6))
