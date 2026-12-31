from functools import partial
from itertools import combinations
from random import Random
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from .ladder import claim, prediction_state, schedule, settle
from .matching import base_weight, choose_pair, estimate, forecasts, opponent_weight, player_weights
from .models import Engine
from .projects import GOMOKU
from .testing import activate, queue_update, sample_game, seed_book, validation


class RecordedDraw:
    def __init__(self, *indices):
        self.indices = iter(indices)
        self.draws = []

    def __call__(self, options, weights=None):
        self.draws.append((options, list(weights) if weights is not None else None))
        return [options[next(self.indices, 0)]]


class MatchingTests(SimpleTestCase):
    def test_sweeps_only_protect_the_inherited_side_during_placement(self):
        for direction in (1, -1):
            seed = 1500 + direction * 550
            rating = 1500 + direction * 180
            prior = seed + direction * 10
            for games in (2, 8, 38, 40, 42):
                normal = estimate(rating, prior, games)
                self.assertEqual(estimate(rating, prior, games, None, direction * games), normal)
                for margin in (0, -direction * games, direction * (games - 1)):
                    self.assertEqual(estimate(rating, prior, games, seed, margin), normal)
                protected = estimate(rating, prior, games, seed, direction * games)
                self.assertEqual(protected, seed if games < 40 else normal)
            better = seed + direction * 100
            self.assertEqual(estimate(better, better, 2, seed, direction * 2), better)

    def test_only_available_placement_player_chooses_by_gap_until_twenty_assignments(self):
        # Engine 1 has no openings left. Every available pairing includes 3.
        ratings = {1: 1500, 2: 1250, 3: 1500, 4: 2000, 5: 1850}
        full = set(combinations((1, 2, 4, 5), 2)) | {(1, 3)}
        played = dict.fromkeys(full - {(1, 3)}, 50)
        pending = {(1, 3): 1}
        for n in (0, 18, 19):
            pick = RecordedDraw()
            pending[2, 3] = n
            choose_pair(ratings, {3: 2050}, played, pending, full, draw=pick)
            if n < 19:
                self.assertEqual(pick.draws, [([2, 4, 5], [1 / 32, 4, 2])])
            else:
                self.assertEqual(pick.draws[0][0], [2, 3, 4, 5])
                self.assertEqual(pick.draws[1][0], [3])

    def test_an_unrelated_available_pair_keeps_the_normal_first_draw(self):
        ratings = {1: 1500, 2: 1550, 3: 1900, 4: 1250}
        full = {(1, 2), (2, 4), (3, 4)}
        pick = RecordedDraw()
        choose_pair(ratings, {}, {(1, 2): 50, (2, 4): 50}, {}, full, draw=pick)
        self.assertEqual(pick.draws[0][0], [1, 2, 3, 4])
        self.assertEqual(pick.draws[1][0], [3, 4])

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

    def test_base_weight_is_linear_and_bounded(self):
        for strength, base in (
            (650, 90),
            (1000, 90),
            (1250, 95),
            (1500, 100),
            (1750, 105),
            (2000, 110),
            (2500, 110),
        ):
            self.assertEqual(base_weight(strength), base)

    def test_lone_release_bonus_tapers_to_zero_after_twenty_pairs(self):
        strength = dict.fromkeys(range(12), 1500)
        assigned = dict.fromkeys(strength, 30)
        for n, expected in ((0, 1300), (1, 1240), (10, 700), (19, 160), (20, 100), (40, 100)):
            assigned[0] = n
            weights = player_weights(strength, assigned)
            self.assertEqual(weights[0], expected)
            self.assertEqual(weights[1], 100)

    def test_releases_share_a_bounded_bonus_in_proportion_to_unassigned_pairs(self):
        strength = {1: 1000, 2: 1500, 3: 2000, 4: 1500}
        weights = player_weights(strength, {1: 50, 2: 0, 3: 5, 4: 15})
        self.assertEqual(weights, {1: 90, 2: 300, 3: 260, 4: 150})
        self.assertEqual(sum(weights.values()), 800)
        # Even with simultaneous updates, the weakest veteran retains half its normal odds.
        self.assertEqual(weights[1] / sum(weights.values()), 0.5 * 90 / 400)
        self.assertEqual(player_weights(strength, {}), {1: 190, 2: 200, 3: 210, 4: 200})

    def test_exhausted_version_cannot_inflate_the_placement_budget(self):
        pick = RecordedDraw()
        choose_pair({1: 1500, 2: 1500, 3: 2000}, {}, {(2, 3): 50}, {}, {(1, 3), (2, 3)}, draw=pick)
        self.assertEqual(pick.draws[0], ([1, 2], [300, 100]))

    def test_each_player_gets_one_ticket_even_with_only_one_distant_rival(self):
        ratings = {1: 800, 2: 1500, 3: 1500, 4: 1500}
        full = {(1, 2), (1, 3)}
        played = {(1, 2): 50, (1, 3): 50, (2, 4): 30}
        pick = RecordedDraw()
        self.assertEqual(choose_pair(ratings, {}, played, {}, full, draw=pick), (1, 4))
        self.assertEqual(pick.draws, [([1, 2, 3, 4], [90, 100, 100, 100]), ([4], [0.0625])])

    def test_pending_pairs_reduce_freshness_without_changing_inherited_strength(self):
        ratings = dict.fromkeys((1, 2, 3), 1500)
        for pending in (0, 1, 10, 19, 20, 21):
            pick = RecordedDraw()
            choose_pair(ratings, {1: 2000}, {(2, 3): 40}, {(1, 2): pending}, set(), draw=pick)
            bonus = 310 * max(0, 20 - pending) / 20
            self.assertEqual(pick.draws[0], ([1, 2, 3], [110 + bonus, 100, 100]))
            self.assertEqual(pick.draws[1], ([2, 3], [0.25, 0.25]))

    def test_both_draws_use_the_same_blended_estimate(self):
        ratings = {1: 1500, 2: 1500, 3: 1750}
        pick = RecordedDraw()
        # Two settled games blend 1500 and 1900 to 1720.
        choose_pair(ratings, {1: 1900}, {(1, 2): 1}, {}, set(), draw=pick)
        self.assertAlmostEqual(pick.draws[0][1][0], 104.4 + 309.4 * 19 / 58)
        self.assertEqual(pick.draws[1], ([2, 3], [2, 4]))

    def test_each_opponent_gets_its_own_weight_at_exact_boundaries_in_both_directions(self):
        gaps = (0, 99.99, 100, 199.99, 200, 299.99, 300, 399.99, 400, 499.99, 500, 600, 900)
        for direction in (-1, 1):
            ratings = {0: 1500, **{i: 1500 + direction * gap for i, gap in enumerate(gaps, 1)}}
            pick = RecordedDraw()
            choose_pair(ratings, {}, {}, {}, set(), draw=pick)
            self.assertEqual(pick.draws[1][0], list(range(1, len(gaps) + 1)))
            self.assertEqual(pick.draws[1][1], [4, 4, 3, 3, 2, 2, 1, 1, 0.5, 0.5, 0.25, 0.125, 1 / 64])

    def test_only_gap_matters_after_the_first_draw(self):
        ratings = {1: 1500, 2: 1500, 3: 1050, 4: 1500, 5: 600}
        pick = RecordedDraw(3, -1)
        pair = choose_pair(ratings, {}, {(1, 4): 48}, {(1, 4): 1}, set(), draw=pick)
        self.assertEqual(pick.draws[1], ([1, 2, 3, 5], [4, 4, 0.5, 1 / 64]))
        self.assertEqual(pair, (4, 5))

    def test_exhausted_players_and_pairs_are_excluded_before_the_relevant_draw(self):
        ratings = dict.fromkeys(range(1, 5), 1500)
        full = {(1, 2), (1, 3), (1, 4), (2, 4)}
        pick = RecordedDraw(2)
        self.assertEqual(choose_pair(ratings, {}, {}, {}, full, draw=pick), (3, 4))
        self.assertEqual(pick.draws[0][0], [2, 3, 4])
        self.assertEqual(pick.draws[1][0], [3])
        self.assertIsNone(choose_pair(ratings, {}, {}, {}, set(combinations(ratings, 2))))
        self.assertIsNone(choose_pair({1: 1500}, {}, {}, {}, set()))
        self.assertIsNone(choose_pair({}, {}, {}, {}, set()))

    def test_sparse_dispatch_checks_one_row_of_opponents(self):
        ratings = dict.fromkeys(range(200), 1500)
        with patch("arena.matching.opponent_weight", wraps=opponent_weight) as weigh:
            a, b = choose_pair(ratings, {}, {}, {}, set(), draw=Random(0).choices)
        self.assertLess(a, b)
        self.assertEqual(weigh.call_count, len(ratings) - 1)


class DispatchTests(TestCase):
    def test_sweeping_weaker_opponents_preserves_the_seed_until_a_mixed_result(self):
        seed_book(5)
        weak, old = activate("Birch"), activate("Aster")
        Engine.objects.filter(active=old).update(match_prior=2054)
        Engine.objects.filter(active=weak).update(match_prior=1250)
        fresh = activate("Aster")
        weak.engine.refresh_from_db()
        self.assertIsNone(weak.engine.match_seed)
        self.assertEqual(fresh.engine.match_seed, 2054)
        for n in range(5):
            draw = RecordedDraw()
            for black in (weak, fresh):
                with patch("arena.ladder.choose_pair", partial(choose_pair, draw=draw)):
                    job = claim(1)
                result = "black" if black == fresh or n == 4 else "white"
                payload = {"black": black.pk, "game": sample_game(job.opening.moves, result)}
                self.assertEqual(settle(job.pk, str(job.lease), payload), 200)
            # Both settlement and dispatch must respect the same floor.
            gap = 2054 - estimate(*prediction_state(weak.engine))
            self.assertEqual(draw.draws[1], ([fresh.pk], [opponent_weight(gap)]))
            weak.engine.refresh_from_db()
            fresh.engine.refresh_from_db()
            self.assertLess(fresh.engine.rating, 2054)
            strength = estimate(*prediction_state(fresh.engine))
            if n < 4:
                self.assertEqual(strength, 2054)
            else:
                self.assertLess(strength, 2054)

    def test_first_draw_after_update_uses_the_previous_private_estimate(self):
        seed_book(1)
        old, strong, newcomer = [activate(name) for name in ("Aster", "Birch", "Clover")]
        # After two games the old estimate is 1750 + 0.55 * (2050 - 1750) = 1915.
        Engine.objects.filter(active=old).update(rating=1750, match_prior=2050, wins=2)
        Engine.objects.filter(active=strong).update(match_prior=1900)
        replacement = queue_update(old)
        check = claim(0)
        self.assertEqual(settle(check.pk, str(check.lease), validation(check)), 200)
        replacement.engine.refresh_from_db()
        self.assertEqual((replacement.engine.rating, replacement.engine.match_prior), (1500, 1915))

        draw = RecordedDraw()
        with patch("arena.ladder.choose_pair", partial(choose_pair, draw=draw)):
            claim(1)
        (players, _), (rivals, weights) = draw.draws
        self.assertEqual(players[0], replacement.pk)
        self.assertEqual(dict(zip(rivals, weights, strict=True)), {strong.pk: 4, newcomer.pk: 0.5})

    def test_reserving_the_last_opening_removes_only_that_pair(self):
        seed_book(1)
        a, b, c = [activate(name) for name in ("Aster", "Birch", "Clover")]
        Engine.objects.filter(active=c).update(match_prior=2000)

        def pick_first(*args):
            return choose_pair(*args, draw=RecordedDraw())

        with patch("arena.ladder.choose_pair", side_effect=pick_first):
            jobs = [claim(slot) for slot in (1, 2, 3)]
            self.assertIsNone(claim(4))
        pairs = [(job.first_id, job.second_id) for job in jobs]
        self.assertEqual(pairs[0], (a.pk, b.pk))
        self.assertEqual(set(pairs[1:]), {(a.pk, c.pk), (b.pk, c.pk)})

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
                with self.assertNumQueries(4):
                    self.assertIsNotNone(schedule(GOMOKU, engines))
