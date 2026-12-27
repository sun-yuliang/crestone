import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from arena.models import Opening
from arena.openings import read_book
from arena.projects import lock_competition


class Command(BaseCommand):
    help = "Validate and import a private opening book, retaining all match history."

    def add_arguments(self, parser):
        parser.add_argument("file", type=Path)
        parser.add_argument("--replace", action="store_true", help="Retire missing positions in this competition.")
        parser.add_argument("--dry-run", action="store_true")

    @transaction.atomic
    def handle(self, file, replace, dry_run, **options):
        try:
            project, rows = read_book(json.loads(file.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        lock_competition(project)
        book = Opening.objects.filter(project=project)
        existing = book.select_for_update().in_bulk()
        keys = set()
        for row in rows:
            key = row["id"]
            keys.add(key)
            if key in existing and existing[key].moves != row["moves"]:
                raise CommandError("Cannot change the moves of a registered opening.")
        if not dry_run:
            Opening.objects.bulk_create(
                [
                    Opening(pk=r["id"], project=project, moves=r["moves"], black_score=r["black_score"])
                    for r in rows
                ],
                update_conflicts=True,
                unique_fields=["id"],
                update_fields=["active", "black_score"],
            )
            if replace:
                book.exclude(pk__in=keys).update(active=False)

        active = keys if replace else keys | {k for k, v in existing.items() if v.active}
        action = "Checked" if dry_run else "Imported"
        self.stdout.write(
            f"{action} {len(rows)} for {project}. "
            f"{len(active)} active openings, {2 * len(active)} games per version pair."
        )
