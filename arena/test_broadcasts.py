from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from .ladder import claim, settle
from .models import Game, Job, Runtime
from .testing import activate, sample_game, seed_book


class BroadcastTests(TestCase):
    def setUp(self):
        self.a = activate("A")
        self.b = activate("B")
        seed_book(8)

    def feed(self, **params):
        response = self.client.get("/broadcasts/", params)
        self.assertIn("no-store", response["Cache-Control"])
        return response.json()

    def finish(self, job, black, ms, winner="black"):
        game = sample_game(job.opening.moves, winner)
        game["ended_ms"] = ms
        self.assertEqual(settle(job.pk, str(job.lease), {"black": black.pk, "game": game}), 200)
        return Game.objects.get(job=job, black=black)

    def test_only_checked_games_with_complete_move_times_are_shown(self):
        job = claim(1)
        self.assertEqual(self.feed(), {"games": [], "cursor": None})
        invalid = sample_game(job.opening.moves)
        invalid["reason"] = "five"
        self.assertEqual(settle(job.pk, str(job.lease), {"black": self.a.pk, "game": invalid}), 400)
        self.assertEqual(self.feed()["games"], [])
        first = self.finish(job, self.a, 2000, "white")
        response = self.feed()
        (item,) = response["games"]
        self.assertEqual(
            item,
            {
                "id": str(first.pk),
                "black": "A",
                "white": "B",
                "opening": job.opening.moves,
                "moves": first.record["moves"],
                "fault_ms": 0,
                "winner": "white",
                "reason": "five",
                "preferred": False,
                "black_version": "v1",
                "white_version": "v1",
            },
        )
        page = self.client.get("/")
        self.assertEqual(page.context["broadcast"], response)
        self.assertContains(page, "最新对局")
        self.assertNotContains(page, "当前版本间")
        self.assertNotContains(page, "个引擎")
        self.assertNotContains(page, "LIVE")
        self.assertNotContains(page, job.opening_id)
        self.assertNotContains(page, str(job.lease))
        self.assertEqual(self.client.get(f"/games/{first.pk}/").status_code, 404)
        self.assertEqual(page.context["total"], 0)
        second = self.finish(claim(1), self.b, 2001, "draw")
        self.assertEqual(self.client.get(f"/games/{first.pk}/").status_code, 200)
        (game,) = self.feed(after=response["cursor"])["games"]
        self.assertEqual((game["id"], game["winner"], game["black"]), (str(second.pk), "draw", "B"))

    def test_newest_finished_leg_wins_even_if_older_games_are_reported_late(self):
        first = self.finish(claim(1), self.a, 2000)
        cursor = self.feed()["cursor"]
        self.finish(claim(1), self.b, 1500)
        self.assertEqual(self.feed(after=cursor), {"cursor": cursor, "games": []})
        tie = self.finish(claim(2), self.a, 2000)
        self.assertEqual([g["id"] for g in self.feed(after=cursor)["games"]], [str(tie.pk)])
        self.assertEqual([g["id"] for g in self.feed()["games"][:2]], [str(tie.pk), str(first.pk)])
        for n in range(3):
            self.finish(claim(n + 3), self.a, 2100 + n)
        with self.assertNumQueries(1):
            latest = self.feed(after=cursor, count=1)
        self.assertEqual([g["id"] for g in latest["games"]], [str(Game.objects.latest("ended_at").pk)])
        self.assertEqual(self.feed(after=latest["cursor"])["games"], [])
        for params in ({"after": "x"}, {"after": "2026-01-01,1"}, {"count": 0}, {"count": 7}, {"author": -1}):
            self.assertEqual(self.client.get("/broadcasts/", params).status_code, 404)

    def test_priority_is_limited_to_recent_games_and_works_for_both_colors(self):
        official = activate("cresto-easy")
        owner = self.b.engine.owner
        owner.is_active = True
        owner.save()
        stamp = timezone.now()

        def add(black, white, age):
            job = Job.objects.create(first=black, second=white, slot=1, finished=stamp)
            game = sample_game([[7, 7], [8, 7], [9, 7]], "black")
            return Game.objects.create(
                job=job,
                black=black,
                white=white,
                black_ms=5,
                white_ms=5,
                result="black",
                reason="five",
                record={"opening": [[7, 7], [8, 7], [9, 7]], "moves": game["moves"]},
                ended_at=stamp - timedelta(seconds=age),
            )

        strong = activate("Strong")
        for version, rating in [(self.a, 1400), (self.b, 2200), (official, 1600), (strong, 1900)]:
            version.engine.rating = rating
            version.engine.save(update_fields=["rating"])

        # Even an owner's game against the strongest opponent is out at seventh.
        add(self.b, strong, 6)
        low = add(self.a, self.b, 4)
        high = add(self.b, official, 5)
        others = [add(self.a, official, 0), add(official, self.a, 1)]
        top = [add(self.a, strong, 2), add(strong, official, 3)]
        guest = self.feed()
        self.assertEqual([g["id"] for g in guest["games"]], [str(g.pk) for g in [low, high, *top, *others]])
        with self.assertNumQueries(1):
            preferred = self.feed(author=owner.pk)
        expected = [high, low, *top, *others]
        self.assertEqual([g["id"] for g in preferred["games"]], [str(g.pk) for g in expected])
        self.assertEqual([g["preferred"] for g in preferred["games"]], [True, True, False, False, False, False])
        self.assertEqual(self.feed(author=owner.pk, count=3)["games"], preferred["games"][:3])
        self.client.force_login(owner)
        page = self.client.get("/")
        self.assertContains(page, f"&amp;author={owner.pk}")
        self.assertEqual(page.context["broadcast"], preferred)
        self.assertEqual(self.feed(), preferred)
        self.client.logout()
        self.assertEqual(self.feed(), guest)
        fresh = add(self.a, official, -1)
        update = self.feed(author=owner.pk, known=[g.pk for g in expected])
        self.assertEqual(update["games"][:3], [{"id": str(g.pk)} for g in [low, *top]])
        self.assertEqual(update["games"][3]["id"], str(fresh.pk))
        self.assertNotIn(str(high.pk), [g["id"] for g in update["games"]])
        add(self.a, official, -2)
        self.assertFalse(any(g["preferred"] for g in self.feed(author=owner.pk)["games"]))

    def test_personal_games_use_signed_in_active_version_before_limiting(self):
        owner = self.a.engine.owner
        owner.is_active = True
        owner.save()
        self.assertNotContains(self.client.get("/"), 'id="broadcast-mine"')
        self.assertEqual(self.client.get("/broadcasts/?mine=1").status_code, 403)
        self.client.force_login(owner)
        self.assertContains(self.client.get("/"), 'id="broadcast-mine"')
        active = activate("A")
        other = activate("Other")
        self.assertEqual(self.feed(mine=1)["games"], [])
        stamp = timezone.now()
        opening = [[7, 7], [8, 7], [9, 7]]
        pairs = [(active, self.b), (self.b, active), (self.a, other)] + [(self.b, other)] * 6
        for i, (black, white) in enumerate(pairs):
            job = Job.objects.create(first=black, second=white, slot=1, finished=stamp)
            Game.objects.create(
                job=job,
                black=black,
                white=white,
                black_ms=5,
                white_ms=5,
                result="black",
                reason="five",
                record={"opening": opening, "moves": sample_game(opening, "black")["moves"]},
                ended_at=stamp + timedelta(seconds=i),
            )
        self.assertFalse(any(g["preferred"] for g in self.feed()["games"]))
        personal = self.feed(mine=1, author=other.engine.owner_id)
        self.assertEqual(personal["active"], str(active.pk))
        self.assertEqual(
            [(g["black"], g["black_version"], g["white"], g["white_version"]) for g in personal["games"]],
            [("B", "v1", "A", "v2"), ("A", "v2", "B", "v1")],
        )
        activate("A")
        self.assertEqual(self.feed(mine=1)["games"], [])

    def test_poll_skips_unchanged_results_and_only_advances_after_a_pair(self):
        urls = ("/?standings=1", f"/games/?engine={self.a.engine_id}")

        def poll(path, revision="-"):
            return self.client.get(path, headers={"X-Ladder-Revision": revision})

        first = poll(urls[0])
        self.assertEqual(first.status_code, 200)
        revision = first["X-Ladder-Revision"]
        self.finish(claim(1), self.a, 2000)
        for url in urls:
            with self.assertNumQueries(1):
                unchanged = poll(url, revision)
            self.assertEqual(unchanged.status_code, 204)
            self.assertEqual(unchanged.content, b"")
            self.assertIn("no-store", unchanged["Cache-Control"])
        self.finish(claim(1), self.b, 2200)
        for url in urls:
            updated = poll(url, revision)
            self.assertEqual(updated.status_code, 200)
            current = updated["X-Ladder-Revision"]
            self.assertNotEqual(current, revision)
            self.assertEqual(poll(url, current).status_code, 204)
            self.assertEqual(poll(url).status_code, 200)
            self.assertEqual(self.client.get(url).status_code, 200)
        activate("A")
        self.assertNotEqual(poll(urls[0], current)["X-Ladder-Revision"], current)

    def test_standings_refresh_is_independent_of_games(self):
        with patch("arena.views.recent_games") as games:
            page = self.client.get("/?standings=1")
            games.assert_not_called()
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(page, 'id="ranking"')
        self.assertNotContains(page, 'id="broadcast"')
        self.assertNotContains(page, 'id="ladder-search"')

    def test_public_rows_are_bounded_and_invalidated_by_language_and_identity(self):
        for i in range(5):
            activate(f"Player-{i}")
        with self.assertNumQueries(1):
            initial = self.client.get("/?standings=1")
        key = initial["X-Standings"]
        with self.assertNumQueries(1):
            same = self.client.get("/?standings=1", headers={"X-Standings": key})
        self.assertEqual(same.status_code, 204)
        self.client.cookies["lang"] = "en"
        translated = self.client.get("/?standings=1", headers={"X-Standings": key})
        self.assertContains(translated, "Engine")
        self.assertNotEqual(key, translated["X-Standings"])
        self.a.engine.name = "Renamed"
        self.a.engine.save(update_fields=["name"])
        changed = self.client.get("/?standings=1", headers={"X-Standings": translated["X-Standings"]})
        self.assertContains(changed, "Renamed")
        self.assertNotContains(changed, "csrfmiddlewaretoken")

    def test_public_notice_validation_and_result_fragment(self):
        from .models import SiteBanner

        before = self.client.get("/banner/")
        headers = {"X-Banner": before["X-Banner"]}
        self.assertEqual(self.client.get("/banner/", headers=headers).status_code, 204)
        SiteBanner.objects.create(text="Updated", published=True)
        self.assertEqual(self.client.get("/banner/", headers=headers).json(), {"text": "Updated"})
        results = self.client.get("/games/", headers={"X-Ladder-Revision": "-"})
        self.assertContains(results, 'class="page games"')
        self.assertNotContains(results, 'class="primary-nav"')

    def test_fault_without_a_stone_and_retired_lease(self):
        job = claim(1)
        game = {
            "result": "black",
            "reason": "timeout",
            "black_ms": 0,
            "white_ms": 60000,
            "moves": [],
            "started_ms": 1000,
            "ended_ms": 61000,
        }
        report = {"black": self.a.pk, "game": game}
        self.assertEqual(settle(job.pk, str(job.lease), report), 200)
        (item,) = self.feed()["games"]
        self.assertEqual((item["moves"], item["fault_ms"], item["reason"]), ([], 60000, "timeout"))
        self.assertEqual(settle(job.pk, str(job.lease), report), 409)
        self.assertEqual(self.feed()["games"], [item])


@override_settings(WORKER_TOKEN="fixture")
class WorkerStatusTests(TestCase):
    def test_lease_check_is_authenticated_read_only_and_batched(self):
        activate("A")
        activate("B")
        seed_book(3)
        first, second = claim(1), claim(2)
        tokens = [str(first.lease), str(second.lease)]
        self.assertEqual(self.client.post("/queue/leases/").status_code, 403)

        def check():
            return self.client.post(
                "/queue/leases/", tokens, content_type="application/json", HTTP_AUTHORIZATION="Bearer fixture"
            ).json()

        with self.assertNumQueries(1):
            self.assertEqual(check(), {"revoked": []})
        replacement = claim(1, resume=True)
        self.assertEqual(check(), {"revoked": [0]})
        Job.objects.filter(pk=second.pk).update(expires=timezone.now())
        self.assertEqual(check(), {"revoked": [0, 1]})
        self.assertEqual(Job.objects.get(pk=first.pk).lease, replacement.lease)
        self.assertFalse(Game.objects.exists())

    def test_current_model_and_guest_instruction_list(self):
        details = [
            "Ubuntu 24.04 LTS",
            "x86_64",
            "glibc 2.39",
            "libstdc++.so.6.0.33",
            "sse2 sse4_2 avx2 avx512f avx512bw avx512_vnni",
            "AMD EPYC 9T95 (5th Gen EPYC, Zen 5c)",
        ]
        with patch("arena.api.claim", return_value=None):
            for runtime in (details, [*details[:-1], "secret\nextra"]):
                self.client.post(
                    "/queue/claim/",
                    {"slot": 0, "protocol": 5, "runtime": runtime},
                    content_type="application/json",
                    HTTP_AUTHORIZATION="Bearer fixture",
                )
        for url in ("/guide/", "/agent.txt"):
            page = self.client.get(url)
            for term in ("Ubuntu 24.04 LTS", "AMD EPYC 9T95", "Zen 5c", "AVX2", "AVX-512 (F, BW, VNNI)"):
                self.assertContains(page, term)
            self.assertNotContains(page, "secret\nextra")

    def test_runtime_report_is_bounded_and_expires(self):
        details = ["test-os 1", "x86_64", "glibc 2.39", "libstdc++.so.6.0.33", "sse2 avx2"]
        with patch("arena.api.claim", return_value=None):
            for runtime in (details, ["wrong"], ["bad/field", *details[1:]]):
                self.client.post(
                    "/queue/claim/",
                    {"slot": 0, "protocol": 5, "runtime": runtime},
                    content_type="application/json",
                    HTTP_AUTHORIZATION="Bearer fixture",
                )
        self.assertEqual(Runtime.objects.get().details, details)
        for url in ("/guide/", "/agent.txt"):
            self.assertContains(self.client.get(url), "glibc 2.39")
        Runtime.objects.update(updated=timezone.now() - timedelta(minutes=11))
        self.assertNotContains(self.client.get("/agent.txt"), "glibc 2.39")
