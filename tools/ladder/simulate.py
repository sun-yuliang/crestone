"""Paired, synthetic queue experiments. No Django, downloads, packages or engine execution."""

import argparse
import heapq
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations
from math import ceil, exp, sqrt
from random import Random
from statistics import mean, stdev
from time import perf_counter

from arena import matching, ratings

from . import baseline

LIMIT = 50
HORIZON = 3600
CHECKS = (2, 6, 12, 24)
GAME_CAP = 40
POLICIES = ("main", "fit", "public", "linear", "adaptive")
FULL_HISTORY = ("exhausted", "refill")
SCENARIOS = ("burst", "solo", "stress", "compact", *FULL_HISTORY)


def linear_weights(strength, assigned):
    """Previous two-draw policy: add up to 30 without changing the opponent draw."""
    return {v: matching.base_weight(mu) + max(0, 30 - assigned.get(v, 0)) for v, mu in strength.items()}


def roster(seed, scenario):
    rng = Random(seed)
    if scenario in FULL_HISTORY:
        # All old pairs have exhausted the book. Only entrants open new edges.
        levels = (800, 1050, 1150, 1400, 1600, 1750, 1950, 2100)
        regulars = {v: s + rng.uniform(-25, 25) for v, s in enumerate(levels)}
        incoming = (2050,) if scenario == "exhausted" else (2050, 1950, 1850, 1250)
        targets = {v: s + rng.uniform(-25, 25) for v, s in enumerate(incoming, 20)}
        previous = {20: targets[20] + rng.uniform(-60, 60)}
        return regulars, targets, previous, {v: "update" if v in previous else "new" for v in targets}
    regulars = {i: 1000 + 1000 * i / 11 + rng.uniform(-25, 25) for i in range(12)}
    kinds = ["new", "new", "update", "jump"]
    if scenario == "solo":
        kinds = [kinds[seed % len(kinds)]]
    targets, previous = {}, {}
    for v, kind in enumerate(kinds, 20):
        skill = rng.uniform(960, 2040)
        targets[v] = skill
        if kind == "update":
            previous[v] = skill + rng.uniform(-60, 60)
        if kind == "jump":
            previous[v] = skill + (1 if skill < 1500 else -1) * rng.uniform(420, 680)
    if scenario == "compact":
        for group in (regulars, targets, previous):
            for v, skill in group.items():
                group[v] = 1500 + 0.4 * (skill - 1500)
    return regulars, targets, previous, dict(zip(targets, kinds, strict=True))


def sample(seed, pair, opening, gap, stress):
    """All policies see the same potential outcome and cost for a pair's kth unused opening."""
    a, b = pair
    rng = Random(f"{seed}/{a}/{b}/{opening}")
    if stress:
        gap += Random(f"style/{seed}/{a}/{b}").gauss(0, 95) + rng.gauss(0, 55)
    advantage = rng.uniform(-30, 30)
    score = duration = 0
    for color in (1, -1):
        p = 1 / (1 + exp(-(gap + color * advantage) / ratings.SCALE))
        draw = 2 * (0.35 if stress else 0.15) * min(p, 1 - p)
        u = rng.random()
        score += 1 if u < p - draw / 2 else 0.5 if u < p + draw / 2 else 0
        duration += rng.uniform(24, 82) * (1.2 if stress else 1)
    return score, duration


def history(seed, skills, stress, openings=4):
    rng = Random(f"history/{seed}")
    series = []
    for a, b in combinations(skills, 2):
        if stress and abs(skills[a] - skills[b]) > 300 and rng.random() < 0.75:
            continue
        for k in range(openings):
            series.append(((a, b), k))
    rng.shuffle(series)
    recorded = defaultdict(float)
    for pair, k in series:
        a, b = pair
        recorded[pair] += sample(seed, pair, k, skills[a] - skills[b], stress)[0]
    scores = {pair: [points, 2 * openings - points] for pair, points in recorded.items()}
    return scores, [pair for pair, _ in series]


def stable(errors, band=75):
    """Confirm at the third consecutive own settlement in range, with no look-ahead."""
    streak = 0
    for game, (at, error, _) in enumerate(errors, 1):
        streak = streak + 1 if error <= band else 0
        if streak == 3:
            return at, 2 * game
    return float("inf"), float("inf")


def record_gap(metrics, pair, estimates, full):
    """Classify the whole field just before reservation, independent of draw order."""
    a, b = pair
    gap = abs(estimates[a] - estimates[b])
    far = gap >= 400
    mixed = any(
        (i, j) not in full and (abs(estimates[i] - estimates[j]) >= 400) != far
        for i, j in combinations(sorted(estimates), 2)
    )
    metrics["estimated_gap"].append(gap)
    metrics["distant"].append(100 * far)
    metrics["distant_only"].append(100 * (far and not mixed))
    if mixed:
        metrics["distant_mixed"].append(100 * far)
    return gap


def trial(params):
    scenario, seed, policy = params
    fit = baseline.fit_ratings if policy == "main" else ratings.fit_ratings
    scheduler = baseline if policy in ("main", "fit") else matching
    rng = Random(f"dispatch/{seed}")
    warm = Random(f"running/{seed}")
    stress = scenario == "stress"
    slots = 2 if stress else 6
    regulars, entrants, prior, kinds = roster(seed, scenario)
    field = regulars | entrants
    center = mean(field.values()) - ratings.BASE
    truth = {v: r - center for v, r in field.items()}
    # Give predecessors distinct IDs so new versions cannot replay their old outcomes.
    openings = LIMIT if scenario in FULL_HISTORY else 4
    scores, series = history(seed, regulars | {v + 100: s for v, s in prior.items()}, stress, openings)
    old = fit(scores)
    forecasts = {v: old.get(v + 100) if policy != "public" else None for v in field}
    seeds = {v: forecasts[v] for v in prior} if policy in ("linear", "adaptive") else {}
    margins = Counter()
    scores = {pair: data for pair, data in scores.items() if pair[1] in regulars}
    played = Counter(dict.fromkeys(scores, openings))
    window = getattr(scheduler, "WAIT_ROUNDS", 0) * len(field)
    recent = [pair for pair in reversed(series) if pair in scores][:window] if window else []
    history_args = (recent,) if window else ()
    draw_options = {"weigh": linear_weights} if policy == "linear" else {}
    public = dict.fromkeys(field, ratings.BASE) | fit(scores)
    counts = Counter()
    for a, b in scores:
        counts[a] += 2 * openings
        counts[b] += 2 * openings
    pending, queue = Counter(), []
    full = set(scores) if openings == LIMIT else set()
    traces = {v: [] for v in entrants}
    assignments = {v: [] for v in field}
    gaps = []
    metrics = defaultdict(list)
    snapshots = [600, 1200, HORIZON]

    def state(v):
        current = public[v], forecasts.get(v), counts[v]
        return (*current, seeds[v], margins[v]) if v in seeds else current

    def dispatch(now, existing=None):
        if seeds:
            draw_options["placements"] = {v: (seed, margins[v]) for v, seed in seeds.items()}
        pair = existing or scheduler.choose_pair(
            public, forecasts, played, pending, full, *history_args, draw=rng.choices, **draw_options
        )
        if not pair:
            return
        a, b = pair
        k = played[pair] + pending[pair]
        assert k < LIMIT
        if not existing and now <= HORIZON:
            estimates = {v: scheduler.estimate(*state(v)) for v in field}
            predicted = record_gap(metrics, pair, estimates, full)
            if any(v in entrants and counts[v] < 100 for v in pair):
                metrics["distant_early"].append(100 * (predicted >= 400))
        if k + 1 == LIMIT:
            full.add(pair)
        pending[pair] += 1
        if window:
            recent.insert(0, pair)
            del recent[window:]
        gap = truth[a] - truth[b]
        points, duration = sample(seed, pair, k, gap, stress)
        if existing:
            duration *= warm.random()
        heapq.heappush(queue, (now + duration, pair, points))
        if existing:
            return
        if now <= HORIZON:
            gaps.append(abs(gap))
            for v in pair:
                if v in entrants and not assignments[v]:
                    metrics[f"{kinds[v]}.initial_gap"].append(abs(gap))
                if v in entrants and counts[v] < 12:
                    metrics[f"{kinds[v]}.early_gap"].append(abs(gap))
                assignments[v].append(now)

    def snapshot(at):
        if at == 600:
            metrics["games600"].extend(counts[v] for v in entrants)
        metrics[f"error{at}"].extend(abs(public[v] - truth[v]) for v in entrants)
        metrics[f"field{at}"].append(mean(abs(public[v] - truth[v]) for v in field))
        ordered = sorted(field, key=lambda v: (-public[v], v))
        metrics[f"order{at}"].append(100 * mean(truth[a] > truth[b] for a, b in combinations(ordered, 2)))

    if scenario == "solo":
        for existing in warm.sample(list(combinations(regulars, 2)), slots):
            dispatch(30, existing)
    else:
        for _ in range(slots):
            dispatch(30)
    done = 0
    while queue:
        now, pair, points = heapq.heappop(queue)
        while snapshots and snapshots[0] < now:
            snapshot(snapshots.pop(0))
        # Follow up only for equal-game comparisons, never add late jobs to time metrics.
        if now > HORIZON and all(2 * len(t) >= GAME_CAP for t in traces.values()):
            break
        done += now <= HORIZON
        pending[pair] -= 1
        if not pending[pair]:
            del pending[pair]
        played[pair] += 1
        a, b = pair
        if policy in ("linear", "adaptive"):
            forecasts[a], forecasts[b] = matching.forecasts(state(a), state(b), points)
            margins[a] += 2 * points - 2
            margins[b] -= 2 * points - 2
        totals = scores.setdefault(pair, [0, 0])
        totals[0] += points
        totals[1] += 2 - points
        public.update(fit(scores))
        for v in pair:
            counts[v] += 2
            if v in traces:
                hidden = scheduler.estimate(*state(v))
                traces[v].append((now, abs(public[v] - truth[v]), abs(hidden - truth[v])))
        dispatch(now)

    for v, trace in traces.items():
        assert 2 * len(trace) >= GAME_CAP
        at, games = stable(trace)
        for group in ("all", kinds[v]):
            metrics[f"{group}.min"].append(min(at, HORIZON) / 60)
            metrics[f"{group}.games"].append(min(games, GAME_CAP))
            metrics[f"{group}.success"].append(100 * (at <= HORIZON))
        metrics["success40"].append(100 * (games <= GAME_CAP))
        metrics["stable24"].append(100 * (max(row[1] for row in trace[9:12]) <= 75))
        metrics["by20"].append(100 * (at <= 1200))
        metrics["visible"].append(ceil(min(at, HORIZON) / 30) / 2)
        metrics["strict"].append(min(stable(trace, 50)[0], HORIZON) / 60)
        metrics["first"].append(trace[0][0] / 60)
        metrics["time12"].append(trace[5][0] / 60)
        metrics["first_wait"].append((assignments[v] or [HORIZON])[0])
        for n in CHECKS:
            _, error, hidden = trace[n // 2 - 1]
            metrics[f"elo{n}"].append(error)
            metrics[f"mmr{n}"].append(hidden)
            if n == 6:
                metrics[f"{kinds[v]}.mmr6"].append(hidden)
    metrics["gap"].extend(gaps)
    metrics["jobs"].append(done)
    for v, times in assignments.items():
        if v in entrants:
            continue
        tier = "low" if truth[v] < 1300 else "high" if truth[v] > 1700 else "mid"
        metrics["no_jobs600"].append(100 * (not times or times[0] > 600))
        metrics[f"{tier}.jobs"].append(len(times))
        # Count both truncated boundary waits, including a whole window for a starved player.
        waits = [b - a for a, b in zip([30, *times], [*times, HORIZON], strict=True)]
        metrics[f"{tier}.idle"].extend(w / 60 for w in waits)
        metrics["worst"].append(max(waits) / 60)
        metrics["no_jobs"].append(100 * (not times))
    return dict(metrics)


def percentile(values, p):
    return sorted(values)[ceil(p * len(values)) - 1]


def report(results, policies):
    for policy in policies:
        trials = results[policy]
        combined = defaultdict(list)
        for row in trials:
            for metric, values in row.items():
                combined[metric].extend(values)
        print(policy)
        for metric, values in sorted(combined.items()):
            print(f"  {metric:18} n={len(values):5} mean={mean(values):7.2f} p90={percentile(values, 0.9):7.2f}")
        reference = "linear" if policy == "adaptive" and "linear" in policies else "main"
        if policy != reference and reference in policies and len(trials) > 1:
            print(f"  paired changes vs {reference}")
            for metric in (
                "all.min",
                "all.games",
                "games600",
                "time12",
                "error600",
                "order3600",
                "gap",
                "worst",
                "strict",
            ):
                diffs = [mean(b[metric]) - mean(a[metric]) for a, b in zip(results[reference], trials, strict=True)]
                margin = 1.96 * stdev(diffs) / sqrt(len(diffs))
                print(f"  delta {metric:14} {mean(diffs):+7.2f} +/- {margin:.2f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=64)
    parser.add_argument("--start", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--scenarios", choices=SCENARIOS, nargs="+", default=SCENARIOS)
    parser.add_argument("--policies", choices=POLICIES, nargs="+", default=POLICIES)
    args = parser.parse_args()
    start = perf_counter()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for scenario in args.scenarios:
            print(scenario, args, flush=True)
            results = {}
            for policy in args.policies:
                params = [(scenario, args.start + i, policy) for i in range(args.seeds)]
                results[policy] = list(pool.map(trial, params))
            report(results, args.policies)
            print(f"elapsed {perf_counter() - start:.1f}s", flush=True)


if __name__ == "__main__":
    main()
