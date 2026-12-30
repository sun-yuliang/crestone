"""Index local public references and backfill accepted releases without a match worker."""

import json
import subprocess
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from arena.detection import REVISION
from arena.detection.index import complete, persist, repair, source_key
from arena.detection.process import scan
from arena.models import StaticProfile
from arena.projects import GOMOKU, PROJECTS
from arena.similarity import backfill, exclusive


def import_reference(project, root, entry):
    name, label = entry["engine"], entry["version"]
    if not (0 < len(name) <= 48 and 0 < len(label) <= 32):
        raise ValueError("Invalid reference name or version")
    author = f"ref:{name.casefold()}"
    if entry.get("github_id"):
        author = f"github:{int(entry['github_id'])}"
    paths = [(root / value).resolve() for value in entry["files"]]
    if not paths or any(not p.is_relative_to(root) or not p.is_file() for p in paths):
        raise ValueError("Missing reference artifact or path outside reference root")
    source = source_key(paths)
    if entry.get("source_sha256", source) != source:
        raise ValueError("Reference content changed")
    existing = StaticProfile.objects.filter(
        project=project,
        reference=name,
        label=label,
        version=None,
        source=source,
        author=author,
        revision=REVISION,
        state="ready",
    ).first()
    if existing:
        return complete(existing), False
    features = scan(files=paths)
    if entry.get("models", 0) > features.get("weights", {}).get("models", 0):
        raise ValueError("Expected network missing")
    if features.get("failures") or (entry.get("archive_sha256") and not features.get("code")):
        raise ValueError("Incomplete public reference")
    if not any(features.values()):
        raise ValueError("Insufficient evidence in reference")
    profile = persist(project=project, reference=name, label=label, features=features, author=author, source=source)
    return complete(profile), True


class Command(BaseCommand):
    help = "Import a reference manifest, resume unfinished indexing and refresh out-of-date profiles."

    def add_arguments(self, parser):
        parser.add_argument("--project", choices=PROJECTS, default=GOMOKU)
        parser.add_argument("--library", type=Path, help="JSON list of public reference releases")
        parser.add_argument("--root", type=Path, help="Local artifact directory for the reference library")
        parser.add_argument(
            "--repair", action="store_true", help="Re-query candidates and fill missing cached pairs"
        )
        parser.add_argument("--retry-failed", action="store_true")

    def handle(self, *args, project, library, root, retry_failed, **options):
        repair_cache = options["repair"]
        if bool(library) != bool(root):
            raise CommandError("Supply both --library and --root")
        added = written = 0
        with exclusive(project):
            if library:
                try:
                    entries = json.loads(library.read_text(encoding="utf-8-sig"))
                    labels = [(item["engine"], item["version"]) for item in entries]
                    if len(set(labels)) != len(labels):
                        raise ValueError("Duplicate reference release")
                    for number, entry in enumerate(entries, 1):
                        try:
                            count, fresh = import_reference(project, root.resolve(), entry)
                        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                            raise CommandError(f"Reference #{number} failed ({type(exc).__name__})") from exc
                        written += count
                        added += fresh
                except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                    raise CommandError(f"Reference import failed ({type(exc).__name__})") from exc
            if added or repair_cache:
                written += repair(project, references_only=not repair_cache)
            written += backfill(project, retry=retry_failed)
            profiles = StaticProfile.objects.filter(project=project, revision=REVISION)
            partial_count = profiles.filter(
                Q(code_state="failed") | Q(weights_state="failed"), state="ready"
            ).count()
            stale = StaticProfile.objects.filter(project=project, version=None).exclude(revision=REVISION).count()
            if stale:
                self.stderr.write(f"{stale} old references skipped. Reimport their manifests.")
            self.stdout.write(
                f"Revision {REVISION}, references added {added}, profiles {profiles.count()}, "
                f"pairs written {written}, failed {profiles.filter(state='failed').count()}, "
                f"partial {partial_count}, insufficient {profiles.filter(state='empty').count()}"
            )
