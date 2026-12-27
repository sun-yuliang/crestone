from pathlib import Path

from django.core.files import File
from django.core.management.base import BaseCommand, CommandError

from arena.projects import GOMOKU, PROJECTS
from arena.submissions import SubmissionError, enqueue


class Command(BaseCommand):
    help = "Submit a new or updated official engine for sandbox validation."

    def add_arguments(self, parser):
        parser.add_argument("--project", choices=PROJECTS, default=GOMOKU)
        parser.add_argument("name")
        parser.add_argument("package", type=Path)

    def handle(self, **options):
        path = options["package"]
        try:
            with path.open("rb") as source:
                version = enqueue(
                    File(source, name=path.name),
                    user=None,
                    project=options["project"],
                    official_name=options["name"],
                )
        except (SubmissionError, OSError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"Queued {version.engine.name} for validation.")
