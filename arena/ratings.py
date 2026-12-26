"""Fit a Bradley-Terry model in Elo units from completed head-to-head scores."""

from collections import defaultdict
from math import exp, fsum, log

BASE = 1500.0
SCALE = 400 / log(10)


def add_score(scores, black, white, result, n=1):
    """Accumulate raw points in version-ID order, independent of stone color."""
    pair = (min(black, white), max(black, white))
    totals = scores.setdefault(pair, [0, 0])
    if result == "draw":
        totals[0] += n / 2
        totals[1] += n / 2
    else:
        winner = black if result == "black" else white
        totals[pair.index(winner)] += n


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
