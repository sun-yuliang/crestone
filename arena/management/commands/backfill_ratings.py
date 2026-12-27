"""Reconstruct missing release histories without changing official standings."""

from collections import Counter
from itertools import groupby

from django.core.management.base import BaseCommand
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Coalesce

from arena.models import Game, Job, RatingPoint, Version
from arena.projects import GOMOKU, PROJECTS
from arena.ratings import BASE, add_score, fit_ratings


def reconstruct(project):
    validation = Job.objects.filter(first=OuterRef("pk"), second=None, finished__isnull=False)
    releases = (
        Version.objects.filter(engine__project=project, status="passed")
        .annotate(published=Coalesce(Subquery(validation.values("finished")[:1]), "created"))
        .order_by("published", "pk")
        .values_list("published", "pk", "engine_id")
    )
    events = [(time, 0, pk, owner) for time, pk, owner in releases]
    results = (
        Game.objects.filter(
            black__engine__project=project, white__engine__project=project, job__finished__isnull=False
        )
        .order_by("job__finished", "job_id", "id")
        .values_list("job__finished", "job_id", "job__opening_id", "black_id", "white_id", "result")
    )
    for (time, job, opening), group in groupby(results.iterator(), key=lambda row: row[:3]):
        events.append((time, 1, job, (opening, [row[3:] for row in group])))

    active, scores, ratings, points = {}, {}, {}, {}
    counts = Counter()
    for _, match, pk, data in sorted(events):
        if not match:
            old = active.get(data)
            if old:
                points[old, counts[old]] = ratings.get(old, BASE)
                scores = {pair: score for pair, score in scores.items() if old not in pair}
                ratings = fit_ratings(scores)
            active[data] = pk
            continue

        opening, games = data
        a, b, _ = games[0]
        # Older schedulers could finish a retired pair. Count those games in
        # the archive without adding a retired version back to the ladder.
        rated = opening and len(games) == 2 and a in active.values() and b in active.values()
        for black, white, result in games:
            counts.update([black, white])
            if rated:
                add_score(scores, black, white, result)
        if rated:
            ratings = fit_ratings(scores)
        for version in (a, b):
            if version in active.values():
                points[version, counts[version]] = ratings.get(version, BASE)
            else:
                points[version, counts[version]] = points.get((version, counts[version] - len(games)), BASE)
    return points


class Command(BaseCommand):
    help = "Replay settled pairs and publication events to fill missing Elo samples."

    def add_arguments(self, parser):
        parser.add_argument("--project", choices=PROJECTS, default=GOMOKU)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, project, dry_run, **options):
        points = reconstruct(project)
        saved = RatingPoint.objects.filter(version__engine__project=project)
        for key in saved.values_list("version_id", "games"):
            points.pop(key, None)
        self.stdout.write(f"{len(points)} missing rating samples")
        if not dry_run:
            RatingPoint.objects.bulk_create(
                [RatingPoint(version_id=v, games=n, rating=r, reconstructed=True) for (v, n), r in points.items()],
                ignore_conflicts=True,
            )
