"""Exercise the database path explicitly with manage.py test tools.ladder.check_database."""

import random
from statistics import median
from time import perf_counter

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from arena.ladder import claim, settle, update_ratings
from arena.models import Engine, Game, Job, Opening, Version
from arena.testing import sample_game, seed_book

from .benchmark import snapshot


def prepare(size):
    _, scores = snapshot(size)
    seed_book(50)
    book = list(Opening.objects.order_by("pk"))
    engines = Engine.objects.bulk_create([Engine(name=f"test-{i}") for i in range(size)])
    versions = Version.objects.bulk_create([Version(engine=e, status="passed") for e in engines])
    for e, v in zip(engines, versions, strict=True):
        e.active = v
    Engine.objects.bulk_update(engines, ["active"])
    finished = timezone.now()
    jobs, games = [], []
    for (a, b), (left, _) in scores.items():
        for k in range(4):
            job = Job(first=versions[a], second=versions[b], opening=book[k], finished=finished)
            jobs.append(job)
            for black, white in [(a, b), (b, a)]:
                winner = a if left >= 1 else b
                result = "draw" if left == 0.5 else "black" if black == winner else "white"
                left -= min(left, 1)
                games.append(
                    Game(
                        job=job,
                        black=versions[black],
                        white=versions[white],
                        result=result,
                        reason="full" if result == "draw" else "five",
                        black_ms=0,
                        white_ms=0,
                    )
                )
    Job.objects.bulk_create(jobs)
    Game.objects.bulk_create(games)
    update_ratings(engines)
    return len(games)


def measure(fn, *args):
    queries = []

    def count(execute, sql, params, many, context):
        queries.append(len(sql))
        return execute(sql, params, many, context)

    start = perf_counter()
    with connection.execute_wrapper(count):
        value = fn(*args)
    return value, (1000 * (perf_counter() - start), len(queries), sum(queries))


class QueueCostTests(TestCase):
    def check_roster(self, size):
        self.addCleanup(random.setstate, random.getstate())
        random.seed(42)
        games = prepare(size)
        dispatch, commit = [], []
        for _ in range(8):
            job, sample = measure(claim, 1)
            dispatch.append(sample)
            for v, result in [(job.first_id, "black"), (job.second_id, "white")]:
                payload = {"black": v, "game": sample_game(job.opening.moves, result)}
                status, sample = measure(settle, job.pk, str(job.lease), payload)
                self.assertEqual(status, 200)
                if v == job.first_id:
                    job = claim(1)
                else:
                    commit.append(sample)
        self.assertEqual(sum(e.games for e in Engine.objects.all()), 2 * (games + 16))
        for name, data in [("dispatch", dispatch), ("return leg", commit)]:
            latency, statements, length = (median(column) for column in zip(*data[1:], strict=True))
            self.assertLessEqual(statements, 20)
            print(
                f"{connection.vendor} {size} versions {games} games {name} {latency:.2f} ms "
                f"{statements} statements {length} SQL characters"
            )

    def test_small(self):
        self.check_roster(16)

    def test_medium(self):
        self.check_roster(64)
