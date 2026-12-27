"""Two soft draws: who needs evidence, then who can supply it."""

from collections import Counter
from math import exp, sqrt, tanh
from random import choices

from .ratings import BASE, SCALE, components

WAIT_ROUNDS = 5


def estimate(rating, prior, games):
    """Blend a rolling prediction with the independent, order-invariant public fit."""
    if prior is None:
        return rating
    return rating + (prior - rating) * (0.1 + 0.9 / (1 + games / 2))


def forecasts(left, right, score):
    """Predict the next pairing strengths from pre-pair snapshots and left's score out of two."""
    a, b = estimate(*left), estimate(*right)

    # Reduce the evidence from opponents who are themselves being placed.
    def advance(mu, other, games, other_games, points):
        reliability = 1 / sqrt(1 + 8 / (4 + other_games))
        expected = 0.5 + 0.5 * tanh(reliability * (mu - other) / (2 * SCALE))
        gain = 48 + 520 / (1 + games / 4)
        return mu + max(-320, min(320, gain * reliability * (points / 2 - expected)))

    return advance(a, b, left[2], right[2], score), advance(b, a, right[2], left[2], 2 - score)


def information(gap):
    # Fisher information for a logistic result, normalized to 1 for equal opponents.
    odds = exp(-abs(gap) / SCALE)
    return 4 * odds / (1 + odds) ** 2


def priorities(ratings, priors, played, pending, full, recent):
    """A crowded skill band should not have more tickets per entrant."""
    games, busy, blocked = Counter(), Counter(), Counter()
    for (a, b), n in played.items():
        games[a] += 2 * n
        games[b] += 2 * n
    for (a, b), n in pending.items():
        busy[a] += n
        busy[b] += n
    for a, b in full:
        blocked.update((a, b))
    strength = {v: estimate(ratings[v], priors.get(v), games[v]) for v in sorted(ratings)}
    info = Counter()
    for (a, b), n in played.items():
        evidence = 2 * n * information(strength[a] - strength[b])
        info[a] += evidence
        info[b] += evidence
    wait = {}
    for age, pair in enumerate(recent):
        for v in pair:
            wait.setdefault(v, age)

    demand = {}
    for v, mu in strength.items():
        if blocked[v] >= len(ratings) - 1:
            continue
        idle = wait.get(v, len(recent) if games[v] else 0) / len(ratings)
        load = 2 * busy[v]
        fresh = 1 + 24 * exp(-(games[v] + load) / 20)
        if not games[v] and not busy[v]:
            fresh += 160
        uncertainty = 1 + 60 / (5 + info[v] + load)
        level = 1 + 0.18 * tanh((mu - BASE) / 320)
        # A prolonged wait can compete even with a stream of first assignments.
        waiting = 3 * idle**3 + 20 * max(0, idle - 2) ** 4
        demand[v] = level * (fresh * uncertainty + waiting) / (1 + busy[v]) ** 1.5
    return demand, strength, info, busy


def opponents(anchor, strength, info, busy, played, pending, full):
    """Rate only one row of the pairing matrix, including a small exploration tail."""
    groups = components(strength, played.keys() | pending.keys())
    target = strength[anchor]
    if not info[anchor] and busy[anchor]:
        # Hedge a stale predecessor when another probe is already in flight.
        target = BASE + (target - BASE) / (1 + busy[anchor])
    weights = {}
    for v, mu in strength.items():
        if v == anchor:
            continue
        pair = (min(anchor, v), max(anchor, v))
        if pair in full:
            continue
        close = 0.006 + information(target - mu) ** 6
        # During placement a known reference is more useful than another unknown.
        reference = 1 + 3 / (1 + info[anchor] / 10) * info[v] / (info[v] + 12)
        learning = 1 + 4 / (1 + info[v] / 10)
        bridge = 4 if groups[anchor] != groups[v] else 1
        repeats = (1 + played.get(pair, 0) / 3) ** 0.65
        load = (1 + busy[v]) * (1 + 5 * pending.get(pair, 0))
        weights[pair] = close * reference * learning * bridge / (repeats * load)
    return weights


def choose_pair(ratings, priors, played, pending, full, recent, *, draw=choices):
    """Counts refer to two-game jobs and keys to ordered, active version IDs."""
    demand, strength, info, busy = priorities(ratings, priors, played, pending, full, recent)
    if not demand:
        return None
    anchor = draw(list(demand), weights=demand.values())[0]
    weights = opponents(anchor, strength, info, busy, played, pending, full)
    return draw(list(weights), weights=weights.values())[0]
