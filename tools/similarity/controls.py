"""Extra real releases, controlled compiler builds, and a small trainable weight control."""

from itertools import combinations

import numpy as np

from arena.detection.tensors import onnx

PROGRAMS = {
    "carbon16": "CARBON16/pbrain-carbon.exe",
    "carbon17": "CARBON17/pbrain-carbon.exe",
    "chis": "CHIS16/pbrain-Chis.exe",
    "xl": "XL16/pbrain-xl.exe",
    "slow16": "SLOWRENJU16/pbrain-SlowRenju16.exe",
    "slow18": "SLOWRENJU18/pbrain-SlowRenju18.exe",
    "slow19": "SLOWRENJU19/pbrain-SlowRenju19.exe",
    "slow20": "SLOWRENJU20/pbrain-SlowRenju_x64.exe",
    "penta19": "PENTAZEN19/pbrain-PentaZen2019_64.exe",
    "penta20": "PENTAZEN20/pbrain-PentaZen20-15.exe",
    "penta21": "PENTAZEN21.15/pbrain-PentaZen21_15.exe",
    "alpha24": "ALPHAGOMOKU.MK24/pbrain-AlphaGomoku.exe",
    "alpha25": "ALPHAGOMOKU.MK25/pbrain-AlphaGomoku.exe",
}
BUILDS = ("mixed.o", "cresto-O2", "cresto-static", "penta-static", "penta-O2", "penta-clang", "rapfi-clang")


def learn(seed):
    """Train a tiny position regressor, then continue on a shifted target."""
    rng = np.random.default_rng(seed)
    w = rng.normal(0, 0.045, (225, 256)).astype("f")
    v = rng.normal(0, 0.05, (256, 1)).astype("f")
    for step in range(80):
        x = rng.integers(-1, 2, (64, 225)).astype("f")
        target = x[:, 112:113] + (0.25 if step >= 64 else 0) * x[:, 113:114]
        hidden = np.tanh(x @ w)
        grad = (hidden @ v - target) / len(x)
        w -= 0.02 * (x.T @ ((grad @ v.T) * (1 - hidden**2)))
        v -= 0.02 * (hidden.T @ grad)
        if step in (63, 79):
            yield w.tobytes() + v.tobytes()


def extra_inputs(root, builds, catalog, temp):
    for name, file in PROGRAMS.items():
        path = catalog / file
        if not path.exists() and name == "slow16":
            # The reference uses the x64 build. The x86 control comes from the same verified archive.
            import zipfile

            with zipfile.ZipFile(catalog / "SLOWRENJU16.zip") as archive:
                path = temp / name
                path.write_bytes(archive.read(file.split("/")[1]))
        yield name, [path]
    for name in BUILDS:
        yield name, [builds / name]
    for name in ("penta", "cresto"):
        yield f"{name}-lib", [builds / f"{name}-O2", builds / "common.so"]
    data = (root / "katagomo26/freestyle15x.onnx").read_bytes()
    values = np.concatenate([x for _, x in onnx(data, include_constants=False)])
    quantized = np.clip(np.rint(values / np.quantile(np.abs(values), 0.999) * 127), -127, 127).astype("i1")
    before, after = learn(117)
    for name, payload in (
        ("int8", quantized.tobytes()),
        ("trained", before),
        ("finetuned", after),
        ("other-training", next(learn(329))),
    ):
        file = temp / f"{name}.int8" if name == "int8" else temp / name
        file.write_bytes(payload)
        yield name, [file]


def extra_controls():
    for a, b in (
        ("rapfi-O2", "mixed.o"),
        ("cresto-O2", "mixed.o"),
        ("cresto-O2", "cresto-static"),
        ("penta-O2", "penta-static"),
        ("penta-O2", "penta-clang"),
        ("rapfi-O2", "rapfi-clang"),
        ("penta20", "penta21"),
        ("slow19", "slow20"),
        ("slow18", "slow20"),
        ("alpha24", "AlphaGomoku"),
        ("alpha25", "AlphaGomoku"),
    ):
        yield "code", a, b, True
    for a, b in combinations(
        ("carbon16", "chis", "xl", "penta19", "slow19", "Jax", "Yixin2018", "rapfi_avx2", "AlphaGomoku"), 2
    ):
        yield "code", a, b, False
    for a, b in (
        ("carbon17", "xl"),
        ("carbon16", "slow16"),
        ("penta19", "slow18"),
        ("penta19", "slow20"),
        ("slow18", "Yixin2018"),
        ("penta-O2", "mixed.o"),
        ("cresto-O2", "penta-O2"),
        ("cresto-static", "penta-static"),
        ("cresto-lib", "penta-lib"),
    ):
        yield "code", a, b, False
    yield "weights", "freestyle15x", "int8", True
    yield "weights", "trained", "finetuned", True
    yield "weights", "trained", "other-training", False
