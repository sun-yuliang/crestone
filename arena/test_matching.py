from collections import Counter
from itertools import combinations
from random import Random
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from .ladder import claim, schedule
from .matching import choose_pair, estimate, forecasts, opponents, priorities
from .models import Engine
from .projects import GOMOKU
from .testing import activate, seed_book


class MatchingTests(SimpleTestCase):
    def test_promotion_and_regression_respond_before_public_elo_catches_up(self):
        self.assertEqual(estimate(1500, None, 0), 1500)
        self.assertEqual(estimate(1500, 1850, 0), 1850)
        strong = (1900, None, 100)
        first, rival = forecasts((1500, None, 0), strong, 2)
        self.assertEqual(first, 1820)
        self.assertTrue(1850 < rival < 1900)
        second, _ = forecasts((1600, first, 2), strong, 2)
        self.assertGreater(estimate(1650, second, 4), 1700)
        fallen, _ = forecasts((1500, 1850, 0), (1500, None, 100), 0)
        self.assertLess(estimate(1400, fallen, 2), 1500)
        self.assertLess(estimate(1400, fallen, 20), estimate(1400, fallen, 2))

    def test_uncertain_rival_and_mature_player_reduce_reaction(self):
        new, known = (1500, None, 0), (1500, None, 100)
        first, second = forecasts(new, known, 2)
        self.assertEqual(forecasts(known, new, 0), (second, first))
        self.assertGreater(first, forecasts(new, new, 2)[0])
        self.assertGreater(first, forecasts(known, known, 2)[0])
        self.assertEqual(forecasts(new, known, 1), (1500, 1500))

    def test_newcomers_high_ratings_waiting_and_concurrent_jobs(self):
        ratings = {1: 1200, 2: 1200, 3: 1800, 4: 1800, 5: 1500}
        played = {(1, 2): 30, (3, 4): 30}

        def demand(pending=None, recent=()):
            return priorities(ratings, {}, played, pending or {}, set(), recent)[0]

        initial = demand()
        self.assertGreater(initial[5], initial[3])
        self.assertTrue(1 < initial[3] / initial[1] < 1.4)
        self.assertGreater(demand(recent=[(3, 4)] * 12)[1], initial[3])
        self.assertGreater(demand(recent=[(3, 4)] * 25)[1], 0.5 * initial[5])
        busy = demand({(3, 5): 1})
        self.assertGreater(initial[5], busy[5])
        self.assertGreater(busy[5], 0)
        self.assertGreater(busy[1], busy[3])

    def test_same_volume_of_lopsided_games_leaves_more_uncertainty(self):
        ratings = {1: 1500, 2: 1500, 3: 1500, 4: 2000}
        demand, _, info, _ = priorities(ratings, {}, {(1, 2): 10, (3, 4): 10}, {}, set(), [])
        self.assertGreater(info[1], info[3])
        self.assertGreater(demand[3], demand[1])

    def test_initial_assignment_uses_prior_then_tracks_new_evidence(self):
        played = dict.fromkeys(combinations((1, 2, 3), 2), 50)
        full = set(played)

        def favorite(rating, prior):
            state = priorities({1: 1150, 2: 1500, 3: 1850, 4: rating}, {4: prior}, played, {}, full, [])
            weights = opponents(4, *state[1:], played, {}, full)
            self.assertEqual(set(weights), {(1, 4), (2, 4), (3, 4)})
            self.assertGreater(min(weights.values()), 0)
            return max(weights, key=weights.get)[0]

        self.assertEqual(favorite(1500, None), 2)
        self.assertEqual(favorite(1500, 1850), 3)
        pending = {(3, 4): 1}
        state = priorities({1: 1150, 2: 1500, 3: 1850, 4: 1500}, {4: 1850}, played, pending, full, [])
        probes = opponents(4, *state[1:], played, pending, full)
        self.assertGreater(probes[2, 4], probes[3, 4])
        played[3, 4] = 1
        self.assertEqual(favorite(1400, 1530), 2)
        played[2, 4] = 3
        self.assertEqual(favorite(1150, 1200), 1)

    def test_bridges_fresh_opponents_and_unreserved_openings(self):
        strength = dict.fromkeys(range(1, 6), 1500)
        played = {(1, 2): 1, (2, 3): 1, (4, 5): 1}
        weights = opponents(1, strength, Counter(), Counter(), played, {}, set())
        self.assertGreater(weights[1, 4], weights[1, 3])
        self.assertGreater(weights[1, 3], weights[1, 2])
        pending = opponents(1, strength, Counter(), Counter({2: 1}), played, {(1, 2): 1}, set())
        self.assertTrue(0 < pending[1, 2] < weights[1, 2])

    def test_no_forced_release_or_exhausted_anchor(self):
        ratings = dict.fromkeys(range(1, 5), 1500)
        full = {(1, 2), (1, 3), (1, 4)}
        played = dict.fromkeys(full, 50) | {(2, 3): 1}

        def take_first(options, weights):
            self.assertGreater(min(weights), 0)
            return [options[0]]

        self.assertEqual(choose_pair(ratings, {4: 1800}, {(1, 2): 1}, {}, set(), [], draw=take_first), (1, 2))
        self.assertEqual(choose_pair(ratings, {4: 1800}, played, {}, full, [], draw=take_first), (2, 3))
        self.assertIsNone(choose_pair(ratings, {}, played, {}, set(combinations(ratings, 2)), []))
        self.assertIsNone(choose_pair({1: 1500}, {}, {}, {}, set(), []))

    def test_sparse_dispatch_evaluates_one_row_not_every_pair(self):
        ratings = dict.fromkeys(range(200), 1500)
        with patch("arena.matching.information", return_value=1) as info:
            a, b = choose_pair(ratings, {}, {}, {}, set(), [], draw=Random(0).choices)
        self.assertLess(a, b)
        self.assertEqual(info.call_count, len(ratings) - 1)


class DispatchTests(TestCase):
    def test_only_active_version_reservations_compete_for_weights(self):
        seed_book(2)
        for name in ("Aster", "cresto-easy"):
            activate(name)
        old = claim(1)
        with patch("arena.ladder.choose_pair", wraps=choose_pair) as weigh:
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

    def test_query_count_does_not_grow_with_roster(self):
        seed_book(4)
        for i in range(10):
            activate(f"Engine-{i}")
            if i in (1, 9):
                engines = list(Engine.objects.all())
                with self.assertNumQueries(5):
                    self.assertIsNotNone(schedule(GOMOKU, engines))
