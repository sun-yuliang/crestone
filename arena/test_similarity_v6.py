"""Static weight matching across container, precision and matrix layout changes."""

import json
import struct
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import lz4.frame
import numpy as np
from django.test import SimpleTestCase, TestCase

from tools.similarity.fetch_library import MODELS, stage_models

from .detection import layers, tensors
from .detection.codec import decode, encode
from .detection.extract import extract
from .detection.index import candidates, complete, persist, repair, terms
from .detection.onnx import initializer, onnx
from .detection.weights import compare_weights
from .models import Comparison, Version
from .projects import GOMOKU
from .similarity import backfill
from .test_similarity import reference, release


def varint(n):
    n &= (1 << 64) - 1
    data = bytearray()
    while n >= 128:
        data.append((n & 127) | 128)
        n >>= 7
    return bytes([*data, n])


def field(k, data):
    if isinstance(data, int):
        return varint(k * 8) + varint(data)
    return varint(k * 8 + 2) + varint(len(data)) + data


def tensor(shape, dtype, body):
    return field(1, b"".join(map(varint, shape))) + field(2, dtype) + body


def network(arrays, extra=b""):
    types = {"f": 1, "b": 3, "B": 2, "e": 10}
    graph = b"".join(field(5, tensor(a.shape, types[a.dtype.char], field(9, a.tobytes()))) for a in arrays)
    return field(1, 9) + field(7, graph + extra)


def matrices(seed, count=8):
    rng = np.random.default_rng(seed)
    return [rng.normal(size=(96, 128)).astype("<f4") for _ in range(count)]


def quantize(arrays):
    # Stress the per-channel case. Adjacent columns use very different scales.
    scale = np.geomspace(2, 35, arrays[0].shape[1])
    return [np.clip(np.rint(a * scale), -127, 127).astype("i1").T for a in reversed(arrays)]


def weights(arrays, extra=b""):
    return extract([("anonymous", network(arrays, extra))])["weights"]


class TensorTests(SimpleTestCase):
    def test_repeated_and_packed_typed_values(self):
        examples = [
            (1, b"\x25" + struct.pack("<f", 1.25) + field(4, struct.pack("<f", 0.5)), [1.25, 0.5]),
            (11, field(10, struct.pack("<d", 2.5)), [2.5]),
            (3, field(5, b"\x00" + varint(-127)) + field(5, 127), [0, -127, 127]),
            (6, field(5, -123456), [-123456]),
            (7, field(7, b"\x02") + field(7, -1), [2, -1]),
            (13, field(11, (1 << 64) - 1), [(1 << 64) - 1]),
            (10, field(5, 0xBC00), [-1.0]),
            (16, field(9, struct.pack("<HH", 0x3F80, 0xC000)), [1.0, -2.0]),
            (21, field(5, 0x81) + field(5, 0xF3), [1, 8, 3]),
            (22, field(9, b"\x8f\x07"), [-1, -8, 7]),
        ]
        for dtype, body, expected in examples:
            with self.subTest(dtype=dtype):
                shape, arr = initializer(memoryview(tensor([len(expected)], dtype, body)))
                self.assertEqual(shape, (len(expected),))
                self.assertEqual(arr.tolist(), expected)

    def test_incomplete_or_ambiguous_data_never_becomes_an_exact_match(self):
        bad = [
            tensor([2], 7, field(7, b"\x01")),
            tensor([1], 7, field(7, b"\x00\x00")),
            tensor([1], 7, field(7, b"\x80")),
            tensor([1], 3, field(5, 128)),
            tensor([1], 2, field(5, -1)),
            tensor([1], 9, field(5, 2)),
            tensor([1], 7, field(7, 1) + field(9, bytes(8))),
            tensor([1], 7, field(9, bytes(8)) + field(14, 1)),
            tensor([1 << 40], 3, field(5, 0)),
            tensor([1] * 33, 3, field(5, 1)),
        ]
        for payload in bad:
            with self.subTest(size=len(payload)), self.assertRaises(ValueError):
                list(onnx(network([], field(5, payload))))
        with self.assertRaises(ValueError):
            list(onnx(network([], field(15, b""))))
        script = b"".join(f"x{i} = {i}\n".encode() for i in range(300))
        result = extract([("pbrain", script), ("weights.onnx", network(matrices(4), field(5, bad[0])))])
        self.assertEqual(result["failures"], ["weights"])
        self.assertEqual(result["weights"], {})
        self.assertTrue(result["code"])

    def test_per_channel_rank_survives_renaming_reordering_and_transposition(self):
        src = matrices(457)
        axes = tensor([3], 7, field(7, b"\x00\x01\x02"))
        zeros = tensor([128], 3, field(5, bytes(128)))
        a = weights(src)
        b = weights(quantize(src), field(5, axes) + field(5, zeros))
        score, evidence = compare_weights(a, b)
        self.assertEqual(evidence["basis"], "layer")
        self.assertEqual(evidence["layer"]["hits"], len(src))
        self.assertGreater(score, 0.93)
        self.assertLess(score, 1)
        self.assertEqual(compare_weights(b, a), (score, evidence))
        self.assertEqual(decode(encode({"weights": b})), {"weights": b})
        self.assertEqual(compare_weights(a, weights(src[::-1]))[0], 1)
        self.assertLess(compare_weights(a, weights([src[0], *src]))[0], 1)
        self.assertTrue(set(terms({"weights": a})) & set(terms({"weights": b})))

    def test_packed_four_bit_weights_in_constant_nodes(self):
        src = matrices(378, 12)
        nodes = []
        for arr in src:
            codes = np.clip(np.rint(arr.T * 2.5), -8, 7).astype("i1").ravel().view("u1")
            packed = (codes[::2] & 15) | (codes[1::2] << 4)
            value = tensor(arr.T.shape, 22, field(9, packed.tobytes()))
            attr = field(1, b"value") + field(5, value)
            nodes.append(field(1, field(4, b"Constant") + field(5, attr)))
        data = network([], b"".join(nodes))
        a, b = weights(src), extract([("test.onnx", data)])["weights"]
        score, evidence = compare_weights(a, b)
        self.assertGreater(score, 0.8)
        self.assertEqual(evidence["basis"], "layer")
        self.assertTrue(set(terms({"weights": a})) & set(terms({"weights": b})))

    def test_onnx_embedded_after_other_content(self):
        src = matrices(173, 5)
        original = weights(src)
        for producer in (b"", field(2, b"onnx.quantize") + field(3, b"1.0")):
            data = b"payload:" + field(1, 9) + producer + network(src)[2:] + b"\x00" * 255
            found = extract([("container", data)])["weights"]
            self.assertEqual(compare_weights(original, found)[0], 1)

    def test_same_shape_and_partial_overlap_are_not_whole_models(self):
        src = matrices(932)
        other = matrices(933)
        a = weights(src)
        for n in (0, 1, 2):
            b = weights(src[:n] + other[n:])
            score, evidence = compare_weights(a, b)
            self.assertEqual(evidence["layer"]["hits"], n)
            self.assertLess(score, 0.4)
        # Shared constants and dense tensors with no signal must stay out of the matrix vote.
        for z in (
            np.zeros((128, 128)),
            np.arange(128)[:, None] * np.ones((1, 128)),
            np.arange(16384).reshape(128, 128),
        ):
            item = weights([*other, z.astype("f")])
            self.assertEqual(len(item["layer"]), len(other) * layers.STRIDE)

    def test_safetensors_bfloat_and_onnx_match_without_loading_models(self):
        src = matrices(102, 3)
        buf = bytearray()
        index = {}
        for i, matrix in enumerate(src):
            start = len(buf)
            buf.extend((matrix.view("<u4") >> 16).astype("<u2").tobytes())
            index[str(i)] = {"dtype": "BF16", "shape": matrix.shape, "data_offsets": [start, len(buf)]}
        header = json.dumps(index).encode()
        data = struct.pack("<Q", len(header)) + header + buf
        b = extract([("renamed", data)])["weights"]
        self.assertGreater(compare_weights(weights(src), b)[0], 0.95)

    def test_shared_quantizer_offsets_do_not_establish_shared_weights(self):
        offsets = np.random.default_rng(501).integers(55, 194, 128)

        def encoded(seed):
            return weights([np.rint(x * 15 + offsets).clip(0, 255).astype("u1") for x in matrices(seed, 12)])

        a, b = encoded(1), encoded(2)
        score, detail = compare_weights(a, b)
        self.assertIsNone(score)
        self.assertTrue(detail["conflicting"])
        self.assertEqual(detail["layer"]["hits"], 0)
        self.assertGreater(compare_weights(a, weights(matrices(1, 12)))[0], 0.9)

    def test_cross_precision_match_inside_a_multi_model_package(self):
        src = matrices(27, 10)
        original = weights(src)
        variant = extract([("extra", network(matrices(914))), ("renamed", network(quantize(src)))])
        self.assertEqual(variant["weights"]["models"], 2)
        score, detail = compare_weights(original, variant["weights"])
        self.assertGreater(score, 0.9)
        self.assertEqual(detail["layer"]["hits"], 10)
        self.assertNotIn("exact", detail)

    def test_signed_mix9_and_all_trailing_bytes(self):
        # Pack independent little-endian 10-bit samples without using the production decoder.
        rng = np.random.default_rng(390)
        codes = rng.integers(-512, 512, 1 << 18, dtype="<i2")
        bits = np.unpackbits(codes.view("u1").reshape(-1, 2), bitorder="little", axis=1)
        packed = np.packbits(bits[:, :10], bitorder="little").tobytes() * 32
        tail = rng.bytes(tensors.MIX9_SIZE - len(packed))
        raw = codes.tobytes() * 32 + tail
        header = struct.pack("<4s4I", tensors.RAPFI, tensors.MIX9, 0, 0, 3) + b"abc"
        a = extract([("source.lz4", lz4.frame.compress(header + packed + tail))])["weights"]
        b = extract([("no-extension", raw)])["weights"]
        self.assertEqual(compare_weights(a, b), (1.0, {"exact": True}))
        changed = raw[:-1] + bytes([raw[-1] ^ 1])
        c = extract([("new.bin", changed)])["weights"]
        self.assertNotIn(sha256(changed).hexdigest(), a["digests"])
        self.assertLess(compare_weights(a, c)[0], 1)
        self.assertGreater(compare_weights(a, c)[0], 0.9)
        with self.assertRaises(ValueError):
            extract([("short", header + packed)])

    def test_layer_budgets_and_one_to_one_assignment(self):
        sketches = set()
        for seed in range(layers.LIMIT * 2 + 1):
            data = matrices(seed, 1)[0]
            layers.add(sketches, data.shape, data)
        packed = layers.encode(sketches)
        self.assertEqual(len(packed), layers.LIMIT * layers.STRIDE)
        self.assertLessEqual(len(layers.anchors(packed)), 64)
        single = packed[: layers.STRIDE]
        self.assertEqual(layers.compare(packed, single * 5)["hits"], 1)
        with self.assertRaises(ValueError):
            list(layers.orientations(single[:-1]))

    def test_only_pinned_model_files_are_staged(self):
        (item,) = json.loads(MODELS.read_text(encoding="utf8"))
        self.assertEqual(sha256(bytes.fromhex(item["sha256"])).hexdigest(), item["source_sha256"])
        with TemporaryDirectory() as folder, patch("urllib.request.urlopen") as request:
            root = Path(folder).resolve()
            dest = root / item["files"][0]
            dest.parent.mkdir()
            dest.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "Unexpected archive digest"):
                stage_models(root)
            request.assert_not_called()


class WeightIndexTests(TestCase):
    def test_reusing_complete_profiles_restores_invalidated_review_flags(self):
        subject = release("Probe", None, model=weights(matrices(400)))
        reference("Library", None, model=weights(quantize(matrices(400))))
        self.assertTrue(Version.objects.get(pk=subject.pk).similar)
        Version.objects.filter(pk=subject.pk).update(similar=False, similarity_ready=False)
        with patch("arena.similarity.scan") as scan:
            self.assertEqual(backfill(GOMOKU), 0)
            scan.assert_not_called()
        subject.refresh_from_db()
        self.assertTrue(subject.similar and subject.similarity_ready)

    def test_matrix_only_recall_late_import_and_cached_evidence(self):
        src = matrices(103)
        a = weights(src)
        b = weights(quantize(src))
        subject = release("Probe", None, model=b)
        # Do not let ordinary byte or numeric postings hide a missing layer index.
        subject.profile.posting_set.exclude(term__startswith="t").delete()
        peer = reference("Other", None, model=a)
        self.assertIn(peer.pk, candidates(subject.profile))
        self.assertIn(subject.profile.pk, candidates(peer))
        self.assertEqual(repair(GOMOKU), 0)
        self.assertEqual(Comparison.objects.count(), 1)
        subject.refresh_from_db()
        self.assertTrue(subject.similar)
        for component in ("weights", "score"):
            page = self.client.get("/similarity/", {"q": "Probe", "component": component})
            self.assertContains(page, "抽样匹配的大矩阵")
            self.assertContains(page, "8 / 8")
            self.assertNotContains(page, a["digests"][0])
            self.assertNotContains(page, str(a["layer"][1]))

    def test_dense_matrix_matches_outside_the_initial_shortlist(self):
        src = matrices(504, 14)
        a, b = weights(src), weights(quantize(src))
        for n in range(24):
            peer = persist(
                project=GOMOKU,
                reference=f"R{n}",
                author=str(n),
                source="a" * 64,
                features={"code": {}, "weights": a},
            )
            complete(peer)
        subject = release("Probe", None, model=b)
        subject.profile.posting_set.exclude(term__startswith="t").delete()
        self.assertEqual(len(candidates(subject.profile, 20)), 20)
        self.assertEqual(len(candidates(subject.profile)), 24)
