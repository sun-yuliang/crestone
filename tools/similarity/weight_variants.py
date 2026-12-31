"""Build controlled variants of a local, public ONNX file in memory. No inference or database."""

import argparse
from pathlib import Path

import numpy as np

from arena.detection.codec import encode
from arena.detection.layers import WIDTHS, anchors
from arena.detection.process import scan
from arena.detection.tensors import onnx
from arena.detection.weights import MAX_MODEL, Weights, compare_weights


def variants(data, mode):
    rng = np.random.default_rng(338)
    for shape, x in onnx(data):
        if x.dtype.kind != "f" or x.size < 4096 or len(shape) < 2 or min(shape[:2]) < 8:
            if mode in ("independent", "int8"):
                yield shape, x
            continue
        x = x.reshape(shape[0], -1).astype("f")
        if mode == "independent":
            x = rng.normal(x.mean(), x.std(), x.shape).astype("f")
        elif mode != "int8":
            x = x[rng.permutation(len(x))][:, rng.permutation(x.shape[1])]
        if mode in ("shuffle-int4", "shuffle-int8", "int8"):
            limit = 7 if mode == "shuffle-int4" else 127
            multiplier = limit / np.maximum(np.abs(x).max(axis=0), 1e-6)
            x = np.rint(x * multiplier).clip(-limit, limit).astype("i1")
        yield shape, x.ravel()


def run(path):
    if path.stat().st_size > MAX_MODEL:
        raise ValueError("Model size limit exceeded")
    metrics = {}
    original = scan(files=[path], metrics=metrics)["weights"]
    data = path.read_bytes()
    print("reference", metrics, "bytes", len(encode({"weights": original})))
    for mode in ("shuffle", "shuffle-int8", "shuffle-int4", "int8", "independent"):
        sample = Weights()
        # Use transformed arrays without another exporter's naming or layout choices.
        sample.collect("ONNX", variants(data, mode), None, None)
        other = sample.finish()
        result = compare_weights(original, other)
        if compare_weights(other, original) != result:
            raise ValueError("Asymmetric evidence")
        score, evidence = result
        shared = {}
        for kind in WIDTHS:
            a, b = (set(anchors(item.get(kind, []), kind)) for item in (original, other))
            shared[kind] = len(a & b)
        print(mode, "score", score, "basis", evidence.get("basis"), "shared projections", shared)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    run(parser.parse_args().reference)
