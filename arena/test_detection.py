"""Synthetic data only. No executable fixtures or model files required."""

import gzip
import io
import subprocess
import tarfile
import tempfile
from pathlib import Path

import lz4.frame
import numpy as np
from django.test import SimpleTestCase

from .detection.code import function
from .detection.extract import extract, members
from .detection.index import compare
from .detection.native import LIB_SYMBOL, RUNTIME
from .detection.process import scan
from .detection.sketch import chunk_hashes
from .detection.weights import near_windows, unzip
from .submissions import upload_digest


def model(data, name="renamed"):
    return extract([(name, data)])


class StaticReaderTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.values = np.random.default_rng(123).normal(0, 0.05, 131072).astype("<f4")
        cls.raw = cls.values.tobytes()
        cls.original = model(cls.raw)

    def test_insertion_resynchronizes_byte_chunks(self):
        a, b = set(), set()
        chunk_hashes(self.raw, 10, a)
        chunk_hashes(self.raw[:1000] + b"new data" + self.raw[1000:], 10, b)
        self.assertGreater(len(a & b) / len(a), 0.98)

    def test_exact_weight_hits_ignore_packing_container_and_name(self):
        for compressed in (gzip.compress(self.raw), lz4.frame.compress(self.raw)):
            for variant in (
                model(compressed),
                model(b"wrapper" + compressed + b"trailer"),
                extract([("w.002", compressed[10000:]), ("w.001", compressed[:10000])]),
            ):
                result = compare(self.original, variant)
                self.assertIsNone(result["code"])
                self.assertEqual(result["score"], 1.0)
                self.assertTrue(result["evidence"]["weights"]["exact"])

    def test_precision_tuning_and_independently_named_shards(self):
        changed = self.values + np.random.default_rng(928).normal(0, 0.0005, self.values.shape)
        for variant in (
            model(self.values.astype("<f2").tobytes()),
            model(changed.astype("<f4").tobytes()),
            extract([("other", self.raw[123456:]), ("one", self.raw[:123456])]),
        ):
            result = compare(self.original, variant)
            self.assertGreater(result["weights"], 0.8)
            self.assertNotIn("exact", result["evidence"]["weights"])

    def test_a_failed_component_does_not_hide_the_other_exact_hit(self):
        data = extract([("pbrain", b"MZbad"), ("renamed", self.raw)])
        result = compare(self.original, data)
        self.assertTrue(result["evidence"]["code"]["failed"])
        self.assertIsNone(result["code"])
        self.assertEqual(result["score"], 1.0)

    def test_same_shape_and_small_or_empty_data_do_not_trigger_reviews(self):
        other = model(np.random.default_rng(941).normal(0, 0.05, self.values.shape).astype("<f4").tobytes())
        evidence = compare(self.original, other)
        self.assertEqual(evidence["evidence"]["weights"]["shape"]["contain"], 1.0)
        self.assertLess(evidence["weights"], 0.1)
        for data in (self.raw[:4096], b"\0" * 100000, b"\xff" * 100000):
            result = compare(self.original, model(data, "model.bin"))
            self.assertIsNone(result["weights"])
            self.assertIsNone(result["score"])

    def test_bounds_and_invalid_members_never_extract(self):
        for data in (gzip.compress(self.raw), lz4.frame.compress(self.raw)):
            with self.assertRaises(OverflowError):
                unzip(memoryview(data), 4096)
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            member = tarfile.TarInfo("pbrain")
            member.type = tarfile.SYMTYPE
            member.linkname = "../outside"
            archive.addfile(member)
        stream.seek(0)
        with self.assertRaises(ValueError):
            list(members(stream))

    def test_all_readers_check_duplicate_paths_and_gzip_integrity(self):
        for names in (("pbrain", "./pbrain"), ("pbrain", "../outside"), ("pbrain",)):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as package:
                for name in names:
                    package.addfile(tarfile.TarInfo(name))
            blob = data.getvalue()
            if len(names) == 1:
                blob = blob[:-4]
            stream = io.BytesIO(blob)
            self.assertIsNone(upload_digest(stream))
            self.assertEqual(stream.tell(), 0)
            with self.assertRaises((ValueError, EOFError)):
                list(members(stream))

    def test_order_does_not_change_close_weight_window_matches(self):
        # Multiple windows can compete for one match. The old order returned one hit or two.
        a = [644702, 300971, 270944, 107136]
        b = [427437, 191745, 508081, 271915]
        self.assertEqual(near_windows(a, b), (2, 4))
        self.assertEqual(near_windows(a, b), near_windows(b, a))

    def test_script_is_data_and_not_executed(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "never"
            script = Path(folder) / "pbrain"
            script.write_text(
                f"#!/usr/bin/env python\nopen({str(marker)!r}, 'w')\n"
                + "".join(f"test_{i} = {i}\n" for i in range(300)),
                encoding="utf8",
            )
            self.assertTrue(scan(files=[script])["code"])
            self.assertFalse(marker.exists())
            script.write_bytes(b"MZbroken")
            with self.assertRaises(subprocess.CalledProcessError):
                scan(files=[script])

    def test_common_libraries_and_compiler_stubs(self):
        for name in ("libc.so.6", "libstdc++.so.6", "libz.so", "onnxruntime.dll", "msvcp140.dll"):
            self.assertTrue(RUNTIME.match(name))
        self.assertFalse(RUNTIME.match("libsearch.so"))
        self.assertTrue(LIB_SYMBOL.match("_ZNSt7__cxx1112basic_string"))
        self.assertFalse(LIB_SYMBOL.match("_ZN6Search6searchEv"))
        self.assertIsNone(function(b"\x90" * 1000, 0, 64, {}))
