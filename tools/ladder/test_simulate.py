from collections import defaultdict
from math import inf
from unittest import TestCase

from .simulate import POLICIES, linear_weights, record_gap, sample, stable, trial


class ExperimentTests(TestCase):
    def test_linear_reference_preserves_the_previous_first_draw(self):
        self.assertEqual(
            linear_weights({1: 600, 2: 1500, 3: 2400}, {2: 12, 3: 31}),
            {1: 120, 2: 118, 3: 110},
        )

    def test_confirmation_requires_three_consecutive_observations(self):
        trace = [(t, error, 0) for t, error in enumerate([75, 42, 76, 20, 50, 60], 1)]
        self.assertEqual(stable(trace), (6, 12))
        self.assertEqual(stable(trace[:-1]), (inf, inf))
        self.assertEqual(stable(trace, 50), (inf, inf))

    def test_opening_cost_and_outcome_are_keyed_by_release(self):
        first = sample(1, (4, 20), 0, 100, True)
        self.assertNotEqual(first, sample(1, (4, 120), 0, 100, True))
        self.assertEqual(first, sample(1, (4, 20), 0, 100, True))

    def test_distant_matches_with_and_without_a_close_pair_elsewhere(self):
        row = defaultdict(list)
        estimates = {1: 1100, 2: 1500, 3: 1510}
        record_gap(row, (1, 2), estimates, set())
        record_gap(row, (2, 3), estimates, set())
        record_gap(row, (1, 3), estimates, {(2, 3)})
        self.assertEqual(row["distant_mixed"], [100, 0])
        self.assertEqual(row["distant_only"], [0, 0, 100])

    def test_exhausted_book_releases_only_pairs_involving_the_update(self):
        row = trial(("exhausted", 4100, "adaptive"))
        self.assertEqual(len(row["distant_early"]), 55)
        self.assertEqual(sum(row["distant"]), sum(row["distant_mixed"]) + sum(row["distant_only"]))
        self.assertEqual(len(row["distant"]), len(row["gap"]))
        self.assertEqual(row["distant"], [100 * (gap >= 400) for gap in row["estimated_gap"]])

    def test_fixed_budget_and_reproducibility(self):
        for policy in POLICIES:
            params = ("stress", 0, policy)
            row = trial(params)
            self.assertEqual(len(row["all.min"]), 4)
            self.assertEqual(len(row["elo24"]), 4)
            self.assertEqual(len(row["games600"]), 4)
            for games, minutes in zip(row["games600"], row["time12"], strict=True):
                self.assertEqual(games >= 12, minutes <= 10)
            self.assertEqual(len(row["gap"]), row["jobs"][0] + 2)
            self.assertTrue(all(0 < value <= 60 for value in row["all.min"]))
            self.assertTrue(all(6 <= value <= 40 for value in row["all.games"]))
        self.assertEqual(row, trial(params))
