"""Choose a pair of current versions. Match estimates never enter public Elo."""

from collections import Counter, defaultdict
from itertools import combinations
from math import exp, tanh

from .ratings import BASE, SCALE

WAIT_ROUNDS = 5


def estimate(rating, prior, games):
    """Trust a replacement's predecessor initially, less after surprising results."""
    if prior is None:
        return rating
    gap = prior - rating
    decay = 1 + min(3, (gap / 280) ** 2)
    return rating + gap * exp(-games * decay / 6)


def information(gap):
    # Fisher information for a logistic result, normalized to 1 for equal opponents.
    odds = exp(-abs(gap) / SCALE)
    return 4 * odds / (1 + odds) ** 2


def components(versions, edges):
    neighbors = defaultdict(list)
    for a, b in edges:
        neighbors[a].append(b)
        neighbors[b].append(a)
    groups = {}
    for version in versions:
        if version in groups:
            continue
        groups[version] = version
        queue = [version]
        for node in queue:
            for other in neighbors[node]:
                if other not in groups:
                    groups[other] = version
                    queue.append(other)
    return groups


def pair_weights(ratings, priors, played, pending, full, recent):
    """All keys are version IDs or ordered ID pairs. Counts are in two-game jobs."""
    games, info, busy = Counter(), Counter(), Counter()
    for (a, b), n in played.items():
        # A lopsided match provides less evidence, but still counts toward volume.
        effective = 2 * n * (0.25 + 0.75 * information(ratings[a] - ratings[b]))
        for v in (a, b):
            games[v] += 2 * n
            info[v] += effective
    for (a, b), n in pending.items():
        busy[a] += n
        busy[b] += n
    groups = components(ratings, played.keys() | pending.keys())
    # Wait is measured in project dispatches, newest first. The bounded history
    # also gives unseen entrants a chance without forcing a particular matchup.
    wait = {}
    for age, pair in enumerate(recent):
        for v in pair:
            wait.setdefault(v, age)

    strength, demand = {}, {}
    for v, rating in ratings.items():
        strength[v] = estimate(rating, priors.get(v), games[v])
        idle = wait.get(v, len(recent)) / len(ratings)
        demand[v] = (1 + idle**3) / (5 + info[v] + 2 * busy[v]) ** 1.2

    weights = {}
    for pair in combinations(sorted(ratings), 2):
        if pair in full:
            continue
        a, b = pair
        gap = strength[a] - strength[b]
        level = (strength[a] + strength[b]) / 2
        # Keep a tail across skill levels and prefer bridges over redundant edges.
        focus = 3 + 12 / (1 + (info[a] + info[b]) / 12)
        value = (0.025 + information(gap) ** focus) * (1 + 0.4 * tanh((level - BASE) / 320))
        if groups[a] != groups[b]:
            value *= 4
        repeats = (1 + played.get(pair, 0) / 3) ** 0.6
        load = (1 + busy[a] + busy[b]) * (1 + 3 * pending.get(pair, 0))
        weights[pair] = (demand[a] + demand[b]) * value / (repeats * load)
    return weights
