from math import isfinite, log10

from django.test import SimpleTestCase, TestCase

from .ladder import claim, settle
from .models import Engine, Game, Version
from .ratings import fit_ratings
from .testing import activate, queue_update, sample_game, seed_book, validation


class RatingTests(SimpleTestCase):
    def test_early_leads_and_clean_sweeps(self):
        for scores, odds in [
            ((2, 0), 5),
            ((4, 0), 9),
            ((10, 1), 10),
            ((1.5, 0.5), 3),
            ((100, 0), 201),
            ((0, 100), 1 / 201),
            ((50, 50), 1),
        ]:
            with self.subTest(scores=scores):
                ratings = fit_ratings({(1, 2): scores})
                self.assertAlmostEqual(ratings[1] - ratings[2], 400 * log10(odds), places=5)
                self.assertAlmostEqual(ratings[1] + ratings[2], 3000)

    def test_shared_opponents_independent_groups_and_order(self):
        scores = {(1, 2): (10, 1), (2, 3): (10, 1), (1, 3): (100, 1), (4, 5): (4, 4)}
        expected = {1: 1900, 2: 1500, 3: 1100, 4: 1500, 5: 1500}
        self.assertEqual(fit_ratings(scores), expected)
        self.assertEqual(fit_ratings(dict(reversed(scores.items()))), expected)
        self.assertEqual(fit_ratings({}), {})

    def test_cycles_and_mixed_opposition(self):
        tied = fit_ratings({(1, 2): (2, 0), (2, 3): (2, 0), (1, 3): (0, 2)})
        self.assertEqual(tied, dict.fromkeys([1, 2, 3], 1500))
        scores = {(1, 2): (70, 30), (2, 3): (0, 100), (1, 3): (0, 100)}
        ratings = fit_ratings(scores)
        self.assertGreater(ratings[3], ratings[1])
        self.assertGreater(ratings[1], ratings[2])
        # At the maximum likelihood solution each player's expected point
        # total matches the observed (continuity-corrected) total.
        for i, target in [(1, 70.5), (2, 30.5), (3, 201)]:
            predicted = sum(
                (101 if 3 in (i, j) else 100) / (1 + 10 ** ((ratings[j] - ratings[i]) / 400))
                for j in ratings
                if j != i
            )
            self.assertTrue(isfinite(predicted))
            self.assertAlmostEqual(predicted, target, places=5)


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
        self.assertAlmostEqual(gap(), 400 * log10(9), places=5)
        finish(claim(1), a.pk, a.pk)
        self.assertAlmostEqual(gap(), 400 * log10(9), places=5)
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
