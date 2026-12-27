"""Regression controls for runtime bias, bounded model parsing and independent rankings."""

import gzip
import io
import json
import struct
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase, TestCase

from .detection import REVISION
from .detection.code import compare_code
from .detection.codec import decode, encode
from .detection.extract import extract, read_input
from .detection.index import candidates, compare, complete, persist
from .detection.stream import GzipInput
from .detection.tensors import onnx
from .management.commands.index_similarity import import_reference
from .models import StaticProfile
from .projects import GOMOKU
from .test_similarity import features, model, release
from .testing import activate


class EvidenceTests(SimpleTestCase):
    def test_runtime_dominates_whole_program_but_not_entry_regions(self):
        a, b = features(1)["code"], features(3)["code"]
        for offset, item in enumerate((a, b)):
            item.update(
                guarded=True,
                probe=list(range(1000 + offset * 100, 1100 + offset * 100)),
                graph=list(range(80)),
                chunk=list(range(80)),
                literal=list(range(180)),
                co_ref=list(range(256)),
                modules=["a" * 64],
            )
        score, evidence = compare_code(a, b)
        self.assertGreater(evidence["core"], 0.9)
        self.assertTrue(evidence["guard"]["limited"])
        self.assertLess(score, 0.1)
        self.assertEqual(compare_code(b, a), (score, evidence))
        self.assertEqual(compare_code(a, a)[0], 1)
        self.assertIsNone(compare_code(a, {**b, "tiny": True})[0])

    def test_library_only_fingerprints_do_not_override_distinct_programs(self):
        def read(unit, blob):
            unit.library = blob.endswith(b"library")
            unit.parts.append(blob)
            unit.count = 30
            start = blob[-1] * 1000
            unit.features["sequence"].update(range(start, start + 300))

        with patch("arena.detection.code.Code.native", read):
            common = ("other", b"MZlibrary")
            a = extract([common, ("pbrain", b"MZa")])
            b = extract([("pbrain", b"MZb"), common])
            self.assertEqual(compare(a, b)["code"], 0)
            self.assertEqual(compare(a, b)["evidence"]["code"]["libraries"], 2)
            self.assertTrue(extract([common])["code"])

    def test_normalized_source_renaming_and_comments(self):
        code = "".join(f"int move{i}(int x) {{ return x * {i} + 3; }}\n" for i in range(105))
        variant = code.replace("move", "step").replace("x", "vertex").replace("return", "/* note */ return")
        a, b = (extract([("engine.cpp", x.encode())]) for x in (code, variant))
        self.assertGreater(compare(a, b)["code"], 0.9)
        self.assertNotEqual(a["code"]["digest"], b["code"]["digest"])
        self.assertFalse(extract([("helper.h", b"// common header\n" * 600)])["code"])

    def test_typed_profile_roundtrip_and_invalid_lengths(self):
        data = features(3, model=model(10))
        data["code"].update(probe=[0, 1, (1 << 64) - 1], guarded=True)
        data["failures"] = ["code"]
        self.assertEqual(decode(memoryview(encode(data))), data)
        with self.assertRaises(ValueError):
            decode(encode(data) + b"more")

    def test_streaming_kata_matches_in_memory_and_rejects_truncation(self):
        rng = np.random.default_rng(336)
        raw = b"".join(
            b"tensor\n@BIN@" + rng.normal(size=131072).astype("<f4").tobytes() + b"\n" for _ in range(10)
        )
        gz = gzip.compress(raw, compresslevel=1)
        source = read_input("m.bin.gz", io.BytesIO(gz), len(gz))
        self.assertIsInstance(source, GzipInput)
        expected = extract([("w", raw)])
        self.assertEqual(expected, extract([("m.bin.gz", source)]))
        with self.assertRaises(OverflowError):
            list(GzipInput(gz[:3], io.BytesIO(gz[3:]), len(gz)).blocks(250))
        with self.assertRaises(ValueError):
            extract([("m", GzipInput(gz[:3], io.BytesIO(gz[3:-1]), len(gz) - 1))])

    def test_onnx_external_descriptors_are_not_evidence(self):
        # Model graph -> initializer -> external_data key/value entry.
        with self.assertRaisesRegex(ValueError, "External tensor"):
            list(onnx(b"\x3a\x06\x2a\x04\x6a\x02\x08\x01"))

    def test_safe_inline_tensor_precision_conversion_and_bad_ranges(self):
        x = np.random.default_rng(25).normal(0, 0.03, 65536).astype("<f4")
        a = extract([("raw", x.tobytes())])

        def safetensors(offset):
            index = {"layer": {"dtype": "F16", "shape": [256, 256], "data_offsets": [offset, 131072]}}
            header = json.dumps(index).encode()
            return struct.pack("<Q", len(header)) + header + x.astype("<f2").tobytes()

        b = extract([("renamed", safetensors(0))])
        self.assertEqual(b["weights"]["formats"], ["Safetensors"])
        self.assertGreater(compare(a, b)["weights"], 0.95)
        with self.assertRaises(ValueError):
            extract([("bad.safetensors", safetensors(999999))])

    def test_two_networks_do_not_affect_code_score(self):
        x = np.random.default_rng(217).normal(0, 0.03, 65536).astype("<f4")
        script = ("pbrain", "".join(f"item{i} = {i}\n" for i in range(300)).encode())
        left = extract([script, ("params", x.tobytes())])
        quantized = np.clip(np.rint(x * 900), -127, 127).astype("i1")
        right = extract([script, ("params.int8", quantized.tobytes())])
        other = extract([script, ("params", x[::-1].tobytes())])
        self.assertGreater(compare(left, right)["weights"], 0.6)
        self.assertLess(compare(left, other)["weights"], 0.1)
        self.assertEqual(compare(left, right)["code"], 1)
        self.assertEqual(compare(left, other)["code"], 1)


class RankingTests(TestCase):
    def test_component_selects_distinct_versions_and_uses_unrounded_score(self):
        old = release("Peer", 0, model=model(400))
        new = release("Peer", 1000, model=model(0))
        release("Probe", 0, model=model(0))
        for lane, expected in (("code", old), ("weights", new)):
            page = self.client.get("/similarity/", {"q": "Probe", "component": lane})
            (row,) = page.context["rows"]
            (item,) = row.matches
            self.assertEqual(item["peer"].version, expected)
            self.assertEqual(item["score"], 100)
            self.assertContains(page, f"v{REVISION} ·")
        safe = self.client.get("/similarity/?component=unknown")
        self.assertEqual(safe.context["component"], "score")

    def test_corroborated_peers_survive_a_crowded_shortlist(self):
        def program(i):
            sketch = features(i)
            sketch["code"].update(functions=100, probe=list(range(32)))
            return sketch

        pool = []
        for i in range(1, 25):
            p = persist(project=GOMOKU, author=str(i), source="x" * 64, features=program(i), reference=f"R{i}")
            complete(p)
            pool.append(p)
        version = activate("Probe")
        subject = persist(
            project=GOMOKU, version=version, author="probe", source=version.fingerprint, features=program(0)
        )
        self.assertEqual(len(candidates(subject, 20)), 20)
        self.assertEqual(candidates(subject), {p.pk for p in pool})

    def test_incremental_import_rejects_an_unexpected_replacement(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("arena.management.commands.index_similarity.scan", return_value=features(1)) as reader,
        ):
            root = Path(tmp).resolve()
            file = root / "app"
            file.write_bytes(b"v1")
            entry = {"engine": "Example", "version": "1", "files": ["app"]}
            self.assertEqual(import_reference(GOMOKU, root, entry), (0, True))
            self.assertEqual(import_reference(GOMOKU, root, entry), (0, False))
            reader.assert_called_once()
            original = StaticProfile.objects.get()
            file.write_bytes(b"v2")
            with self.assertRaises(ValueError):
                import_reference(GOMOKU, root, dict(entry, source_sha256=original.source))
            self.assertEqual(StaticProfile.objects.get().pk, original.pk)
            self.assertEqual(import_reference(GOMOKU, root, entry), (0, True))
            self.assertNotEqual(StaticProfile.objects.get().pk, original.pk)
