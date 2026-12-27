"""Compare every pair from a separate cohort without reusing the calibration labels."""

import argparse
import json
from itertools import combinations
from pathlib import Path

from arena.detection import REVIEW_PERCENT, REVISION
from arena.detection.code import compare_code
from arena.detection.process import scan

from .fetch_library import stage


def validate(root):
    entries = json.loads(Path(__file__).with_name("validation.json").read_text(encoding="utf8"))
    stage(root, entries)
    samples = {}
    for entry in entries:
        path = root / entry["files"][0]
        sample = scan(files=[path])["code"]
        samples[entry["engine"] + entry["version"]] = sample
    pairs = []
    for a, b in combinations(samples, 2):
        score, _ = compare_code(samples[a], samples[b])
        pairs.append({"a": a, "b": b, "same_family": a[:-2] == b[:-2], "score": score})
    print("Revision", REVISION, "empty", [key for key, value in samples.items() if not value])
    for same in (True, False):
        group = [pair for pair in pairs if pair["same_family"] == same]
        scored = [p for p in group if p["score"] is not None]
        alerts = [p for p in scored if p["score"] > REVIEW_PERCENT / 100]
        print(
            "Same family" if same else "Other family",
            "total",
            len(group),
            "scored",
            len(scored),
            "alerts",
            len(alerts),
        )
        for pair in group if same else alerts:
            print(pair["a"], pair["b"], pair["score"])
    return pairs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(validate(args.root.resolve()), indent=2), encoding="utf8")
