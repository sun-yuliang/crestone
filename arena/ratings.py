"""Regularized Bradley-Terry ratings, computed only from public ladder results."""

from collections import defaultdict
from math import log

import numpy as np

BASE = 1500.0
SCALE = 400 / log(10)
PRIOR_SD = 320.0
PRECISION = (SCALE / PRIOR_SD) ** 2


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


def _step(i, j, curvature, gradient, precision):
    """Solve the regularized graph Laplacian without a large dense matrix."""
    n = len(gradient)
    diagonal = precision + np.bincount(i, curvature, n) + np.bincount(j, curvature, n)
    if n <= 64:
        hessian = np.diag(diagonal)
        hessian[i, j] = hessian[j, i] = -curvature
        return np.linalg.solve(hessian, gradient)

    # Diagonally preconditioned conjugate gradients, one product per edge.
    residual = gradient.copy()
    direction = residual / diagonal
    product = residual @ direction
    tolerance = product * 1e-16
    step = np.zeros(n)
    for _ in range(min(n, 80)):
        flux = curvature * (direction[i] - direction[j])
        action = precision * direction + np.bincount(i, flux, n) - np.bincount(j, flux, n)
        alpha = product / (direction @ action)
        step += alpha * direction
        residual -= alpha * action
        scaled = residual / diagonal
        updated = residual @ scaled
        if updated <= tolerance:
            break
        direction = scaled + (updated / product) * direction
        product = updated
    return step


def _fit(i, j, left, right, x, precision):
    total = left + right

    def loss(x):
        gap = x[i] - x[j]
        likelihood = left * np.logaddexp(0, -gap) + right * np.logaddexp(0, gap)
        return likelihood.sum() + (precision * x) @ x / 2

    for _ in range(40):
        p = 1 / (1 + np.exp(np.clip(x[j] - x[i], -700, 700)))
        error = left - total * p
        gradient = np.bincount(i, error, len(x)) - np.bincount(j, error, len(x)) - precision * x
        if np.max(np.abs(gradient)) < 1e-11:
            break
        delta = _step(i, j, total * p * (1 - p), gradient, precision)
        # Backtrack only large steps. One distant, already-decided edge
        # must not limit progress across the rest of a long ladder.
        if np.max(np.abs(delta[i] - delta[j])) > 1.5:
            before = loss(x)
            for _ in range(16):
                if loss(x + delta) <= before:
                    break
                delta /= 2
        x += delta
    return total * p * (1 - p)


def _calibrate(x, i, j, curvature):
    """Estimate dispersion once per connected group; discount poorly measured players."""
    n = len(x)
    info = np.bincount(i, curvature, n) + np.bincount(j, curvature, n)
    # Only evidence beyond eight equivalent even games helps set the scale.
    weight = 1 - 2 / np.maximum(2, info)
    if not weight.any():
        return PRECISION
    group = components(range(n), zip(i, j, strict=True))
    labels = [group[v] for v in range(n)]
    # One diagonal variance correction and two virtual population samples.
    variance = x**2 + 1 / (PRECISION + info)
    pooled = (2 / PRECISION + np.bincount(labels, weight * variance)) / (2 + np.bincount(labels, weight))
    return np.clip(1 / pooled[labels], PRECISION, 4 * PRECISION)


def fit_ratings(scores):
    """Return MAP Elo for each played version. Use one weak prior per player, not per opponent."""
    edges = sorted(pair for pair, points in scores.items() if sum(points))
    if not edges:
        return {}
    ids = sorted({v for pair in edges for v in pair})
    index = {v: k for k, v in enumerate(ids)}
    i, j = np.array([(index[a], index[b]) for a, b in edges]).T
    left, right = np.array([scores[pair] for pair in edges], dtype=float).T
    x = np.zeros(len(ids))
    curvature = _fit(i, j, left, right, x, PRECISION)
    precision = _calibrate(x, i, j, curvature)
    if np.any(precision > PRECISION):
        _fit(i, j, left, right, x, precision)
    return {v: round(BASE + SCALE * float(x[k]), 6) for k, v in enumerate(ids)}
