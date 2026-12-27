from collections import Counter
from io import StringIO
from itertools import combinations
from math import isfinite, log

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from .ladder import claim, settle
from .matching import estimate
from .models import Engine, Game, RatingPoint, Version
from .ratings import fit_ratings
from .testing import activate, queue_update, sample_game, seed_book, validation


class RatingTests(SimpleTestCase):
    def assert_optimum(self, scores, *, calibrated=False):
        ratings = fit_ratings(scores)
        remainder = Counter()
        for (a, b), (left, right) in scores.items():
            expected = (left + right) / (1 + 10 ** ((ratings[b] - ratings[a]) / 400))
            remainder[a] += left - expected
            remainder[b] -= left - expected
        variance = 320**2
        if calibrated:
            top = max(ratings, key=ratings.get)
            variance = (ratings[top] - 1500) * 400 / log(10) / remainder[top]
            self.assertTrue(160**2 - 0.01 <= variance < 320**2)
        for v, rating in ratings.items():
            self.assertTrue(isfinite(rating))
            self.assertAlmostEqual(remainder[v], (rating - 1500) * 400 / log(10) / variance, places=5)
        return ratings

    def test_early_leads_and_clean_sweeps(self):
        for scores in [(2, 0), (4, 0), (10, 1), (1.5, 0.5), (100, 0), (0, 100), (50, 50)]:
            with self.subTest(scores=scores):
                ratings = self.assert_optimum({(1, 2): scores})
                self.assertAlmostEqual(ratings[1] + ratings[2], 3000)
        gap = fit_ratings({(1, 2): (2, 0)})[1] - 1500
        self.assertTrue(150 < gap < 165)
        multiple = self.assert_optimum({(1, i): (2, 0) for i in range(2, 9)})
        self.assertGreater(multiple[1] - multiple[2], 2 * gap)

    def test_shared_opponents_independent_groups_and_order(self):
        scores = {(1, 2): (10, 1), (2, 3): (10, 1), (1, 3): (100, 1), (4, 5): (4, 4)}
        expected = self.assert_optimum(scores)
        self.assertEqual(expected[2], 1500)
        self.assertEqual(expected[1] + expected[3], 3000)
        self.assertEqual((expected[4], expected[5]), (1500, 1500))
        self.assertEqual(fit_ratings(dict(reversed(scores.items()))), expected)
        self.assertEqual(fit_ratings({}), {})
        self.assertEqual(fit_ratings({(1, 2): (0, 0)}), {})

    def test_cycles_and_mixed_opposition(self):
        tied = fit_ratings({(1, 2): (2, 0), (2, 3): (2, 0), (1, 3): (0, 2)})
        self.assertEqual(tied, dict.fromkeys([1, 2, 3], 1500))
        ratings = self.assert_optimum({(1, 2): (70, 30), (2, 3): (0, 100), (1, 3): (0, 100)}, calibrated=True)
        self.assertGreater(ratings[3], ratings[1])
        self.assertGreater(ratings[1], ratings[2])

    def test_sparse_solver_and_extreme_ordered_field(self):
        self.assert_optimum({(i, i + 1): (100, 0) for i in range(100)})
        self.assert_optimum(dict.fromkeys(combinations(range(65), 2), (100, 0)))

    def test_calibration_is_local_to_interleaved_components(self):
        close = dict.fromkeys(combinations(range(0, 24, 2), 2), (4, 4))
        close[0, 2] = (6, 2)
        wide = {(1, 3): (100, 0), (3, 5): (100, 0)}
        local = self.assert_optimum(close, calibrated=True)
        self.assertEqual(fit_ratings(close | wide), local | fit_ratings(wide))
        self.assertEqual(fit_ratings(wide | close), local | fit_ratings(wide))


class RatingSettlementTests(TestCase):
    def test_only_complete_pairs_of_current_versions_contribute(self):
        a, b = activate("A"), activate("B")
        seed_book(6)

        def gap():
            return Engine.objects.get(pk=a.engine_id).rating - Engine.objects.get(pk=b.engine_id).rating

        def finish(job, black, winner):
            result = "black" if winner == black else "white"
            game = sample_game(job.opening.moves, result)
            self.assertEqual(settle(job.pk, str(job.lease), {"black": black, "game": game}), 200)

        for i in range(5):
            job = claim(1)
            finish(job, a.pk, a.pk)
            if i == 0:
                self.assertEqual(gap(), 0)
            finish(claim(1), b.pk, b.pk if i == 4 else a.pk)
        self.assertAlmostEqual(gap(), 332.946884, places=5)
        finish(claim(1), a.pk, a.pk)
        self.assertAlmostEqual(gap(), 332.946884, places=5)
        candidate = queue_update(a)
        check = claim(0)
        self.assertEqual(settle(check.pk, str(check.lease), validation(check)), 200)
        self.assertEqual(gap(), 0)
        next_pair = claim(1)
        self.assertEqual((next_pair.first_id, next_pair.second_id), (b.pk, candidate.pk))
        finish(next_pair, b.pk, candidate.pk)
        self.assertEqual(gap(), 0)
        self.assertEqual(Game.objects.count(), 12)
        self.assertEqual(Version.objects.get(pk=a.pk).wins, 10)
        self.assertEqual(Version.objects.get(pk=candidate.pk).games, 0)
        self.assertEqual(Engine.objects.get(pk=b.engine_id).rating, 1500)

    def test_rebuild_and_late_results_never_advance_or_publish_private_estimates(self):
        a, b = activate("A"), activate("B")
        seed_book(2)
        Engine.objects.filter(pk=a.engine_id).update(match_prior=2100)
        job = claim(1)
        payload = {"black": a.pk, "game": sample_game(job.opening.moves, "black")}
        self.assertEqual(settle(job.pk, str(job.lease), payload), 200)
        a.engine.refresh_from_db()
        self.assertEqual((a.engine.match_prior, a.engine.rating), (2100, 1500))
        job = claim(1)
        payload = {"black": b.pk, "game": sample_game(job.opening.moves, "white")}
        self.assertEqual(settle(job.pk, str(job.lease), payload), 200)
        self.assertEqual(settle(job.pk, str(job.lease), payload), 409)
        a.engine.refresh_from_db()
        hidden, public = a.engine.match_prior, a.engine.rating
        self.assertGreater(hidden, 2100)
        self.assertAlmostEqual(public, 1660.49427)
        self.assertEqual(RatingPoint.objects.get(version=a).rating, public)
        Engine.objects.filter(pk=a.engine_id).update(rating=900)
        for dry_run in (True, False, False):
            call_command("rebuild_ladder", dry_run=dry_run, stdout=StringIO())
            a.engine.refresh_from_db()
            self.assertEqual(a.engine.rating, 900 if dry_run else public)
            self.assertEqual(a.engine.match_prior, hidden)
            self.assertEqual(RatingPoint.objects.count(), 2)
        self.assertNotContains(self.client.get("/"), str(hidden))
        for _ in range(2):
            fresh = activate("A")
            self.assertEqual(fresh.engine.match_prior, estimate(public, hidden, 2))
            self.assertEqual(fresh.engine.rating, 1500)
