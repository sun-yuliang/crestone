from math import inf
from unittest import TestCase

from .simulate import POLICIES, sample, stable, trial


class ExperimentTests(TestCase):
    def test_confirmation_requires_three_consecutive_observations(self):
        trace = [(t, error, 0) for t, error in enumerate([75, 42, 76, 20, 50, 60], 1)]
        self.assertEqual(stable(trace), (6, 12))
        self.assertEqual(stable(trace[:-1]), (inf, inf))
        self.assertEqual(stable(trace, 50), (inf, inf))

    def test_opening_cost_and_outcome_are_keyed_by_release(self):
        first = sample(1, (4, 20), 0, 100, True)
        self.assertNotEqual(first, sample(1, (4, 120), 0, 100, True))
        self.assertEqual(first, sample(1, (4, 20), 0, 100, True))

    def test_fixed_budget_and_reproducibility(self):
        for policy in POLICIES:
            params = ("stress", 0, policy)
            row = trial(params)
            self.assertEqual(len(row["all.min"]), 4)
            self.assertEqual(len(row["elo24"]), 4)
            self.assertEqual(len(row["gap"]), row["jobs"][0] + 2)
            self.assertTrue(all(0 < value <= 60 for value in row["all.min"]))
            self.assertTrue(all(6 <= value <= 40 for value in row["all.games"]))
        self.assertEqual(row, trial(params))
