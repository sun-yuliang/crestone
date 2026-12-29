"""Local CPU microbenchmarks of the same synthetic snapshot for both algorithms."""

from itertools import combinations
from random import Random
from statistics import median
from time import perf_counter

from arena import matching, ratings

from . import baseline
from .simulate import sample


def snapshot(n):
    rng = Random(42)
    field = {v: rng.uniform(950, 2050) for v in range(n)}
    # Up to 12 distinct opponents per player, four pairs per opponent.
    edges = [(a, b) for a, b in combinations(field, 2) if min(b - a, n - b + a) <= 6]
    scores = {}
    for a, b in edges:
        left = sum(sample(42, (a, b), k, field[a] - field[b], False)[0] for k in range(4))
        scores[a, b] = (left, 8 - left)
    rng.shuffle(edges)
    args = (field, dict.fromkeys(field), dict.fromkeys(edges, 4), {}, set(), edges[: 5 * n])
    return args, scores


def milliseconds(fn, *args, **kwargs):
    fn(*args, **kwargs)
    times = []
    for _ in range(7):
        start = perf_counter()
        fn(*args, **kwargs)
        times.append(1000 * (perf_counter() - start))
    return median(times)


def main():
    print("versions edges policy dispatch_ms fit_ms")
    for size in (16, 64, 256):
        args, scores = snapshot(size)
        for name, scheduler, solver in (("main", baseline, baseline), ("adaptive", matching, ratings)):
            inputs = args if scheduler is baseline else args[:-1]
            dispatch = milliseconds(scheduler.choose_pair, *inputs, draw=Random(42).choices)
            fit = milliseconds(solver.fit_ratings, scores)
            print(size, len(scores), name, f"{dispatch:.3f}", f"{fit:.3f}", flush=True)


if __name__ == "__main__":
    main()
