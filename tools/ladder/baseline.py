"""Frozen main (735abe0) for the offline experiment. Never imported by the queue."""

from collections import Counter, defaultdict
from itertools import combinations
from math import exp, fsum, log, tanh

from arena.ratings import BASE, SCALE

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


def fit_ratings(scores):
    """Map version IDs to Elo. Each unordered edge occurs once, with two point totals."""
    opponents = defaultdict(list)
    for (a, b), (left, right) in sorted(scores.items()):
        if not left and not right:
            continue
        # A single virtual draw prevents infinite odds on a clean sweep.
        if not left or not right:
            left += 0.5
            right += 0.5
        opponents[a].append((b, left, right))
        opponents[b].append((a, right, left))

    # Exact fits along a spanning tree give a fast start even on a sparse
    # ladder. Never use the previous ratings or the order of job completion.
    strengths = {}
    groups = []
    for first in sorted(opponents):
        if first in strengths:
            continue
        group = [first]
        strengths[first] = 0.0
        for i in group:
            for j, points, conceded in opponents[i]:
                if j not in strengths:
                    group.append(j)
                    strengths[j] = strengths[i] - log(points / conceded)
        groups.append(group)

    # Newman's accelerated Bradley-Terry iteration, in log strength units.
    for _ in range(1000):
        change = 0.0
        for i, current in strengths.items():
            won = lost = 0.0
            for j, points, conceded in opponents[i]:
                gap = current - strengths[j]
                ratio = exp(-abs(gap))
                lower = ratio / (1 + ratio)
                higher = 1 / (1 + ratio)
                p, q = (higher, lower) if gap >= 0 else (lower, higher)
                won += points * q
                lost += conceded * p
            step = log(won / lost)
            strengths[i] = current + step
            change = max(change, abs(step))
        if change < 1e-10:
            break

    # Only differences inside a connected component are identifiable.
    ratings = {}
    for group in groups:
        center = fsum(strengths[i] for i in group) / len(group)
        for i in group:
            ratings[i] = round(BASE + SCALE * (strengths[i] - center), 6)
    return ratings


def choose_pair(ratings, priors, played, pending, full, recent, *, draw):
    """Original first-assignment override with no vacated slot."""
    weights = pair_weights(ratings, priors, played, pending, full, recent)
    seen = {v for pair in played.keys() | pending.keys() for v in pair}
    replacement = max((v for v in ratings if v not in seen and priors[v] is not None), default=None)
    if replacement is not None:
        weights = {pair: w for pair, w in weights.items() if replacement in pair}
    if weights:
        return draw(list(weights), weights=weights.values())[0]
