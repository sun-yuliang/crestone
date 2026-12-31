"""Labelled static controls. Use a disposable SQLite database, never the live arena."""

import argparse
import gzip
import json
import tempfile
import time
from itertools import chain
from pathlib import Path
from statistics import median

import django
import lz4.frame
import numpy as np
from django.conf import settings
from django.core.management import call_command

from arena.detection import REVISION
from arena.detection.process import scan
from arena.detection.tensors import onnx


def inputs(root, builds, temp):
    for file in sorted(root.glob("*/pbrain-*.exe")):
        yield file.stem.removeprefix("pbrain-"), [file]
    for file in sorted((root / "katagomo/engine").glob("*.exe")):
        yield file.stem, [file]
    for file in sorted((root / "katagomo26").glob("*.onnx")):
        yield file.stem, [file]
    for file in sorted((root / "rapfi25").glob("*.lz4")):
        yield file.name.split(".")[0], [file]
    for file in sorted((root / "katagomo/weights").glob("*.gz")):
        yield file.name.split(".")[0], [file]
    for name in ("rapfi-O2", "rapfi-O3", "rapfi-edited", "search-O2.o", "search-O3.o", "katagomo-linux"):
        if (builds / name).is_file():
            yield name, [builds / name]
    if (builds / "rapfi-O2").is_file() and (root / "jax25/pbrain-Jax.exe").is_file():
        yield "extra-code", [builds / "rapfi-O2", root / "jax25/pbrain-Jax.exe"]

    def write(name, data):
        file = temp / name
        file.write_bytes(data)
        return file

    needed = ["rapfi25/mix9svqfreestyle_bsmix.bin.lz4", "jax25/pbrain-Jax.exe", "katagomo26/freestyle15x.onnx"]
    if not all((root / file).is_file() for file in needed):
        return
    rapfi = (root / needed[0]).read_bytes()
    raw = lz4.frame.decompress(rapfi)
    yield "rename", [write("unknown.data", rapfi)]
    yield "recompress", [write("network.dat", gzip.compress(raw, compresslevel=1))]
    yield "split", [write("model.002", rapfi[5123456:]), write("model.001", rapfi[:5123456])]
    wrapper = (root / needed[1]).read_bytes()
    yield "embedded-lz4", [write("embedded", wrapper + rapfi + b"\0" * 128)]
    yield "embedded-raw", [write("embedded-raw", wrapper + raw + b"\0" * 128)]
    data = (root / needed[2]).read_bytes()
    # Keep the original float initializer fixture. Shape constants can promote
    # concatenated float32 weights to float64 and corrupt the perturbation test.
    values = np.concatenate([x for _, x in onnx(data, include_constants=False)])
    yield "embedded-onnx", [write("onnx-data", wrapper + data)]
    yield "fp16", [write("parameters", values.astype("<f2").tobytes())]
    rng = np.random.default_rng(725)
    changed = values + rng.normal(0, 0.001, len(values)).astype("<f4")
    yield "perturbed", [write("modified", changed.tobytes())]
    yield "shards", [write("first", changed[:124321].tobytes()), write("last", changed[124321:].tobytes())]
    yield "independent", [write("random", rng.normal(0, 0.04, len(values)).astype("<f4").tobytes())]


def controls():
    r, k = "rapfi_avx2", "katagomo_freestyle-15"
    for target in ("rapfi_avxvnni", "rapfi_avx512", "rapfi_avx512vnni"):
        yield "code", r, target, True
    for target in (
        "katagomo_caro-15",
        "katagomo_freestyle-20",
        "katagomo_renju-15",
        "katagomo_standard-15",
        "gom15x_opencl",
        "gom15x_trt",
        "gom20x_trt",
        "caro20x_opencl",
    ):
        yield "code", k, target, True
    for target in ("rapfi-O3", "rapfi-edited", "search-O2.o", "search-O3.o", "extra-code"):
        yield "code", "rapfi-O2", target, True
    # Different source snapshots, OS, ABI and toolchain. Report these separately.
    yield "code", "rapfi-O2", r, "cross"
    yield "code", "katagomo-linux", k, "cross"
    for a in (r, "rapfi_avx512", k, "gom15x_opencl", "rapfi-O2", "katagomo-linux"):
        for b in ("AlphaGomoku", "cresto", "embryo26", "Jax", "Yixin2018"):
            yield "code", a, b, False
    yield "code", r, k, False
    yield "code", "cresto", "embryo26", False
    yield "code", "rapfi-O2", "katagomo-linux", False
    base = "mix9svqfreestyle_bsmix"
    for target in ("rename", "recompress", "split", "embedded-lz4", "embedded-raw"):
        yield "weights", base, target, True
    for target in ("embedded-onnx", "fp16", "perturbed", "shards"):
        yield "weights", "freestyle15x", target, True
    for a in (base, "mix9svqstandard_bs15", "mix9svqrenju_bs15_white"):
        for b in ("freestyle15x", "standard15x", "renju15x", "caro_b10", "tworule_20x_b18", "independent"):
            yield "weights", a, b, False
    yield "weights", "freestyle15x", "independent", False


def run(root, builds, temp, catalog=None):
    from .controls import extra_controls, extra_inputs

    samples, labels = inputs(root, builds, temp), list(controls())
    if catalog:
        samples = chain(samples, extra_inputs(root, builds, catalog, temp))
        labels.extend(extra_controls())
    labels = list(dict.fromkeys(labels))
    db = temp / "bench.sqlite3"
    settings.configure(
        INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "arena"],
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": db}},
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        USE_TZ=True,
    )
    django.setup()
    from django.db import connection

    from arena.detection.index import candidates, compare, persist, unpack
    from arena.models import Engine, Posting, StaticProfile, Version
    from arena.projects import GOMOKU

    call_command("migrate", verbosity=0)
    initial = db.stat().st_size
    gallery, costs = {}, {}
    for i, (name, paths) in enumerate(samples):
        metrics = {}
        start = time.perf_counter()
        features = scan(files=paths, metrics=metrics)
        metrics["wall_s"] = round(time.perf_counter() - start, 3)
        engine = Engine.objects.create(project=GOMOKU, name=f"sample-{i}")
        version = Version.objects.create(engine=engine, status="passed")
        start = time.perf_counter()
        profile = persist(
            project=GOMOKU, version=version, author=str(i), source=version.fingerprint, features=features
        )
        StaticProfile.objects.filter(pk=profile.pk).update(complete=True)
        metrics["index_ms"] = round(1000 * (time.perf_counter() - start), 2)
        metrics["profile_bytes"] = len(profile.features)
        metrics["state"] = profile.state
        costs[name] = metrics
        gallery[name] = profile
        print(name, metrics, flush=True)

    targets = {}
    timings, checks, skipped = [], [], []
    for component, a, b, label in labels:
        if a not in gallery or b not in gallery:
            skipped.append([a, b])
            continue
        # Query from the submitted variant towards the gallery's original.
        if b not in targets:
            targets[b] = {}
            for limit in (1, 5, 10, 20, 40, None):
                start = time.perf_counter()
                targets[b][limit] = candidates(gallery[b], limit) if limit else candidates(gallery[b])
                if limit is None:
                    timings.append((time.perf_counter() - start) * 1000)
        start = time.perf_counter()
        score = compare(unpack(gallery[a]), unpack(gallery[b]))[component]
        checks.append(
            {
                "a": a,
                "b": b,
                "component": component,
                "positive": label,
                "score": round(score, 6) if score is not None else None,
                "deep_ms": round(1000 * (time.perf_counter() - start), 2),
                "recalled": [k or "default" for k, ids in targets[b].items() if gallery[a].pk in ids],
            }
        )
    if not checks:
        connection.close()
        raise SystemExit("No complete control pairs found. Check the input directories.")
    result = {
        "revision": REVISION,
        "samples": len(gallery),
        "postings": Posting.objects.count(),
        "disk_bytes": db.stat().st_size - initial,
        "total_wall_s": round(sum(x["wall_s"] for x in costs.values()), 3),
        "total_cpu_s": round(sum(x["cpu_s"] for x in costs.values()), 3),
        "median_cpu_s": median(x["cpu_s"] for x in costs.values()),
        "mean_candidates": round(sum(len(x[None]) for x in targets.values()) / len(targets), 2),
        "median_retrieval_ms": round(median(timings), 2),
        "median_compare_ms": median(x["deep_ms"] for x in checks),
        "median_index_ms": median(x["index_ms"] for x in costs.values()),
        "median_wall_s": median(x["wall_s"] for x in costs.values()),
        "peak_mib": max(x["peak_mib"] for x in costs.values()),
        "checks": checks,
        "missing": skipped,
        "costs": costs,
    }
    for component in ("code", "weights"):
        group = [x for x in checks if x["component"] == component]
        pos = [x for x in group if x["positive"] is not False]
        neg = [x for x in group if x["positive"] is False]
        result[component] = {
            "positives": len(pos),
            "unscored": sum(x["score"] is None for x in group),
            "controls": len(neg),
            "retrieval": {k: sum(k in x["recalled"] for x in pos) for k in (1, 5, 10, 20, 40, "default")},
            "thresholds": {
                t: {
                    "detected": sum("default" in x["recalled"] and (x["score"] or 0) > t for x in pos),
                    "false_alerts": sum("default" in x["recalled"] and (x["score"] or 0) > t for x in neg),
                    "direct_false_alerts": sum((x["score"] or 0) > t for x in neg),
                }
                for t in (0.4, 0.5, 0.6, 0.8)
            },
        }
    connection.close()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("builds", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--catalog", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        report = run(args.root.resolve(), args.builds.resolve(), Path(directory), args.catalog)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
    print(report["code"], report["weights"], report["missing"])
