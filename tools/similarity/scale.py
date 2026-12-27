"""Disposable SQLite load test for typed lookups with a crowded family and background noise."""

import argparse
import random
import tempfile
from pathlib import Path
from statistics import median
from time import perf_counter

import django
from django.conf import settings
from django.core.management import call_command

from arena.detection import REVISION


def synthetic(index):
    # All samples share a small boilerplate vocabulary. 32 contain the probe's
    # application features. The others carry distinct random fingerprints.
    rng = random.Random(index)
    own = random.Random(0 if index <= 32 else index)
    features = {"digest": f"{index:064x}", "functions": 64}
    for key in ("sequence", "chunk", "graph", "function", "call", "constant", "literal", "co_ref", "probe", "wide"):
        data = [own.getrandbits(64) for _ in range(180)] + [rng.getrandbits(64) for _ in range(40)]
        if key in ("sequence", "graph", "constant"):
            data.extend(range(6))
        features[key] = sorted(data)
    return {"code": features, "weights": {}}


def run(path, count):
    settings.configure(
        INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "arena"],
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": path}},
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        USE_TZ=True,
    )
    django.setup()
    from django.db import connection, transaction

    from arena.detection.index import candidates, persist, save_pairs
    from arena.models import Engine, Posting, StaticProfile, Version
    from arena.projects import GOMOKU

    call_command("migrate", verbosity=0)
    start = perf_counter()
    initial = path.stat().st_size
    expected = set()
    with transaction.atomic():
        for i in range(1, count + 1):
            peer = persist(
                project=GOMOKU, author=str(i), reference=str(i), source=f"{i:064x}", features=synthetic(i)
            )
            if i <= 32:
                expected.add(peer.pk)
        StaticProfile.objects.update(complete=True)
        engine = Engine.objects.create(project=GOMOKU, name="probe")
        version = Version.objects.create(engine=engine, status="passed")
        probe = persist(
            project=GOMOKU, version=version, author="probe", source=version.fingerprint, features=synthetic(0)
        )
    print("revision", REVISION, "gallery", count, "build s", round(perf_counter() - start, 2), flush=True)
    print("postings", Posting.objects.count(), "growth MiB", round((path.stat().st_size - initial) / 2**20, 2))
    timings = []
    for _ in range(21):
        start = perf_counter()
        ids = candidates(probe)
        timings.append(1000 * (perf_counter() - start))
    print(
        "warm lookup ms",
        round(median(timings[1:]), 2),
        "recall",
        len(expected & ids),
        "/ 32",
        "candidates",
        len(ids),
    )
    for _ in range(2):
        start = perf_counter()
        written = save_pairs(probe, ids)
        print("pairs written", written, "ms", round(1000 * (perf_counter() - start), 2))
    connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=1000)
    args = parser.parse_args()
    if args.size < 32:
        parser.error("Use at least 32 profiles")
    with tempfile.TemporaryDirectory() as folder:
        run(Path(folder) / "scale.sqlite3", args.size)
