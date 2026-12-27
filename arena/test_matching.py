from itertools import combinations, pairwise
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from .ladder import claim
from .matching import estimate, pair_weights
from .testing import activate, seed_book


class MatchingTests(SimpleTestCase):
    def test_replacement_prior_fades_smoothly_and_faster_when_surprised(self):
        self.assertEqual(estimate(1500, 1850, 0), 1850)
        self.assertEqual(estimate(1500, None, 0), 1500)
        values = [estimate(1200, 1850, n) for n in (0, 2, 4, 6, 12)]
        self.assertTrue(all(a > b for a, b in pairwise(values)))
        self.assertLess(values[-1], 1201)
        self.assertLess((values[1] - 1200) / 650, (estimate(1750, 1850, 2) - 1750) / 100)

    def test_tiered_opponents_follow_a_falling_replacement_without_cutoffs(self):
        played = dict.fromkeys(combinations((1, 2, 3), 2), 50)
        full = set(played)

        def distribution(rating):
            weights = pair_weights({1: 1150, 2: 1500, 3: 1850, 4: rating}, {4: 1850}, played, {}, full, [])
            self.assertEqual(set(weights), {(1, 4), (2, 4), (3, 4)})
            self.assertGreater(min(weights.values()), 0)
            return [weights[v, 4] / sum(weights.values()) for v in (1, 2, 3)]

        easy, medium, hard = distribution(1500)
        self.assertTrue(0.75 < hard < 0.96)
        self.assertGreater(medium, easy)
        played[3, 4] = 2
        self.assertGreater(distribution(1430)[1], 0.6)
        played[2, 4] = 3
        self.assertGreater(distribution(1150)[0], 0.6)

    def test_level_wait_and_parallel_reservations_are_soft_preferences(self):
        ratings = {1: 1200, 2: 1200, 3: 1800, 4: 1800}
        initial = pair_weights(ratings, {}, {}, {}, set(), [])
        self.assertGreater(initial[3, 4], initial[1, 2])
        self.assertGreater(initial[1, 2], initial[1, 3])
        self.assertGreater(initial[1, 3], 0)
        aged = pair_weights(ratings, {}, {}, {}, set(), [(3, 4)] * 15)
        self.assertGreater(aged[1, 2], aged[3, 4])
        busy = pair_weights(ratings, {}, {}, {(3, 4): 1}, set(), [])
        self.assertGreater(busy[1, 2], busy[3, 4])
        self.assertGreater(busy[3, 4], 0)

    def test_bridges_and_fresh_opponents_receive_extra_weight(self):
        ratings = dict.fromkeys(range(1, 6), 1500)
        played = {(1, 2): 1, (2, 3): 1, (4, 5): 1}
        weights = pair_weights(ratings, {}, played, {}, set(), [])
        self.assertGreater(weights[1, 4], weights[1, 3])
        self.assertGreater(weights[1, 3], weights[1, 2])


class DispatchTests(TestCase):
    def test_only_active_version_reservations_compete_for_weights(self):
        seed_book(2)
        for name in ("Aster", "cresto-easy"):
            activate(name)
        old = claim(1)
        with patch("arena.ladder.pair_weights", wraps=pair_weights) as weigh:
            replacement = activate("Aster")
            first = claim(2)
            second = claim(3)
            self.assertIsNone(claim(4))
        self.assertEqual(first.second_id, replacement.pk)
        self.assertNotEqual(old.first_id, first.first_id)
        self.assertNotEqual(first.opening_id, second.opening_id)
        self.assertEqual(weigh.call_args_list[0].args[3], {})
        pair = (first.first_id, first.second_id)
        self.assertEqual(weigh.call_args_list[1].args[3], {pair: 1})
        self.assertEqual(weigh.call_args_list[2].args[4], {pair})
