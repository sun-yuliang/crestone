"""Apply a new public model to active versions without replaying private forecasts."""

from django.core.management.base import BaseCommand
from django.db import transaction

from arena.ladder import locked_engines, update_ratings
from arena.projects import GOMOKU, PROJECTS


class Command(BaseCommand):
    help = "Recompute the active public ladder. Keep historical rating samples intact."

    def add_arguments(self, parser):
        parser.add_argument("--project", choices=PROJECTS, default=GOMOKU)
        parser.add_argument("--dry-run", action="store_true")

    @transaction.atomic
    def handle(self, project, dry_run, **options):
        engines = list(locked_engines(project))
        before = [e.rating for e in engines]
        update_ratings(engines)
        changed = sum(e.rating != old for e, old in zip(engines, before, strict=True))
        if dry_run:
            transaction.set_rollback(True)
        self.stdout.write(f"{changed} of {len(engines)} ratings changed" + (" (dry run)" if dry_run else ""))
