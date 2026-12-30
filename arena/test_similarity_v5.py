"""Application attribution, incomplete evidence and revision isolation."""

import gzip
import struct
from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase, TestCase

from .detection import REVISION
from .detection.code import application_root, compare_code
from .detection.extract import extract, joined
from .detection.index import compare, complete, persist
from .detection.native import (
    LOADER,
    MARKERS,
    TERMINATE,
    Section,
    application_ranges,
    data_references,
    runtime_bounds,
    startup_main,
)
from .detection.tensors import onnx
from .detection.weights import compare_weights
from .models import Comparison, StaticProfile
from .projects import GOMOKU
from .similarity import backfill, pending_versions
from .test_similarity import features, model, release
from .testing import activate


class AttributionTests(SimpleTestCase):
    def test_startup_uses_the_actual_first_argument_inside_text(self):
        # LEA with a negative displacement, MOV with an absolute argument and an indirect PLT call.
        lea = b"\x48\x8d\x3d" + struct.pack("<i", -39)
        self.assertEqual(startup_main(bytes(32) + lea + b"\xff\x15" + bytes(4), 4000, 4032), 4000)
        mov = b"\x48\xc7\xc7" + struct.pack("<I", 4032)
        self.assertEqual(startup_main(mov + b"\xe8" + bytes(48), 4000, 4000), 4032)
        self.assertIsNone(startup_main(mov + b"\xe8" + bytes(4), 4000, 4000))
        self.assertIsNone(startup_main(lea + bytes(96), 4000, 4000))

    def test_short_launcher_can_forward_to_a_local_body(self):
        part = Section(100, b"\xe9" + struct.pack("<i", 11) + bytes(200), [100, 116], set(), 64, {}, main=100)
        self.assertEqual(application_root(part, part.starts), 116)
        part.ignored.add(116)
        self.assertEqual(application_root(part, part.starts), 100)

    def test_linker_ordering_and_split_hot_code(self):
        image = Section(100, bytes(10000), [], set(), 64, {}, entry=3000, main=1200)
        with patch("arena.detection.native.runtime_bounds", return_value=(3800, 8200)):
            self.assertEqual(application_ranges(image), [(100, 3000), (8200, 10100)])
            image.main = 9500
            self.assertEqual(application_ranges(image), [(8200, 10100)])
            image.main = 4500
            self.assertEqual(application_ranges(image), [])
        with patch("arena.detection.native.runtime_bounds", return_value=(7000, None)):
            image.main = 2800
            self.assertEqual(application_ranges(image), [(2800, 7000)])
            image.main = 9000
            self.assertEqual(application_ranges(image), [])
        image.main = None
        self.assertEqual(application_ranges(image), [])

    def test_strings_alone_never_establish_boundaries(self):
        refs = {50000 + 100 * j: MARKERS[s] for j, s in enumerate(TERMINATE + LOADER)}
        image = Section(1000, bytes(256), [], set(), 64, refs, entry=1000)
        self.assertEqual(runtime_bounds(image), (None, None))
        block = bytearray()
        for address in refs:
            block.extend(b"\x48\x8d\x05" + struct.pack("<i", address - 1000 - len(block) - 7))
        image.body = bytes(block)
        self.assertEqual(runtime_bounds(image), (1000, 1042))
        image.body = image.body[:7] + b"\x90" * 1500 + image.body[7:]
        self.assertEqual(runtime_bounds(image), (None, None))
        for text in (b"free(): invalid pointer", b"chunk_main_arena (fwd)", b"pthread_mutex_lock.c"):
            self.assertLess(data_references([(7, text + b"\x00")])[7], 0)

    def test_similar_neighbours_do_not_substitute_for_main(self):
        a, b = features(0)["code"], features(1)["code"]
        for i, c in enumerate((a, b)):
            c.update(
                rooted=True,
                guarded=True,
                probe=list(range(100)),
                root=list(range(i * 80, i * 80 + 64)),
                graph=list(range(100)),
                function=list(range(65)),
                chunk=list(range(100)),
                literal=list(range(120)),
                co_ref=list(range(200)),
            )
        score, detail = compare_code(a, b)
        self.assertIsNone(score)
        self.assertTrue(detail["unconfirmed"])
        self.assertEqual(compare_code(b, a), (score, detail))
        b["root"] = a["root"]
        self.assertGreater(compare_code(a, b)[0], 0.9)
        self.assertIsNone(compare_code(a, dict(b, sequence=[1]))[0])
        self.assertIsNone(compare_code(a, dict(a, tiny=True))[0])

    def test_sparse_chunk_and_numeric_evidence(self):
        a, b = model(0), model(300)
        for w in (a, b):
            w.update(number=list(range(30)), chunk=list(range(19)))
        self.assertIsNone(compare_weights(a, b)[0])
        a, b = model(0), model(300)
        a["number"] = [i << 16 for i in range(100)]
        b["number"] = [n | 65535 for n in a["number"]]
        b["chunk"] = a["chunk"]
        self.assertEqual(compare_weights(a, b), (None, {"conflicting": True}))
        self.assertEqual(compare_weights(a, a)[0], 1)

    def test_independent_models_and_missing_shards(self):
        files = [("net.001", b"first"), ("net.003", b"third")]
        self.assertEqual(list(joined(files)), files)
        self.assertEqual(list(joined([("net.002", b"b"), ("net.001", b"a")])), [("net", b"ab")])
        parts = [(f"net-{n}.gz", gzip.compress(b"x" * 100)) for n in [1, 2]]
        self.assertEqual(list(joined(parts)), parts)
        with self.assertRaises(ValueError):
            list(onnx(b"\x3a\x04\x2a\x02\x10\x01"))

    def test_bundled_helpers_and_partial_reads(self):
        def identify(unit, blob):
            unit.library = blob.endswith(b"library")
            unit.tiny = blob.endswith(b"stub")
            unit.parts.append(blob)
            start = blob[-1] * 1024
            unit.features["sequence"].update(range(start, start + 400))
            unit.count = 40

        with patch("arena.detection.code.Code.native", identify):
            helper = ("tool", b"MZcommon")
            lib = ("renamed", b"MZlibrary")
            standalone = extract([("pbrain", b"MZapp")])
            app = extract([helper, ("pbrain", b"MZapp"), lib])
            self.assertEqual(compare(standalone, app)["code"], 1)
            self.assertEqual(compare(app, extract([helper]))["code"], 0)
            self.assertFalse(extract([("pbrain", b"MZstub"), lib])["code"])
        rng = np.random.default_rng(17)
        weights = rng.normal(size=65536).astype("<f4").tobytes()
        program = b"".join(f"item{i} = {i}\n".encode() for i in range(300))
        result = extract([("pbrain", program), ("w", weights), ("bad.safetensors", bytes(9000))])
        self.assertTrue(result["code"])
        self.assertEqual(result["weights"], {})
        self.assertEqual(result["failures"], ["weights"])


class IndexTests(TestCase):
    def test_a_partial_scan_is_retryable_and_the_valid_lane_stays_available(self):
        release("Other", 0, model=model(0))
        v = activate("Amber")
        partial = features(0)
        partial["failures"] = ["weights"]
        p = persist(project=GOMOKU, author="amber", version=v, source=v.fingerprint, features=partial)
        complete(p)
        self.assertFalse(pending_versions(GOMOKU).exists())
        self.assertEqual(pending_versions(GOMOKU, retry=True).get(), v)
        page = self.client.get("/similarity/?q=Amber&component=weights")
        self.assertContains(page, "检测失败")
        self.assertContains(self.client.get("/similarity/?q=Amber&component=code"), "100.0%")
        with (
            patch("arena.similarity.scan", return_value=features(0, model=model(0))),
            patch("django.db.models.fields.files.FieldFile.open"),
        ):
            v.package = "sample"
            v.save(update_fields=["package"])
            backfill(GOMOKU, retry=True)
        self.assertFalse(pending_versions(GOMOKU, retry=True).exists())
        self.assertContains(self.client.get("/similarity/?q=Amber&component=weights"), "100.0%")

    def test_abstention_cannot_rank_or_flag_and_stale_entries_are_excluded(self):
        for i, name in enumerate(("One", "Two")):
            v = activate(name)
            f = features(i)
            f["code"].update(rooted=True, root=list(range(i * 200, i * 200 + 100)))
            p = persist(project=GOMOKU, author=name, version=v, source=v.fingerprint, features=f)
            complete(p)
        self.assertIsNone(Comparison.objects.get().score)
        page = self.client.get("/similarity/")
        self.assertEqual([r.scan_state for r in page.context["rows"]], ["empty", "empty"])
        self.assertNotContains(page, "score-open")
        v.refresh_from_db()
        self.assertFalse(v.similar)
        StaticProfile.objects.filter(pk=p.pk).update(revision=REVISION - 1)
        self.assertFalse(Comparison.objects.filter(first__revision=REVISION, second__revision=REVISION).exists())
        self.assertTrue(pending_versions(GOMOKU).exists())
