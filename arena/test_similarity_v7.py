"""Coverage of transformed networks, untrusted containers and candidate selection."""

import io
import zipfile
from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase, TestCase

from .detection import layers
from .detection.codec import decode, encode
from .detection.containers import archive, array
from .detection.extract import extract, joined
from .detection.index import candidates, compare, terms
from .detection.onnx import block_matrices
from .detection.weights import compare_weights
from .test_similarity import reference, release
from .test_similarity_v6 import field, matrices, network, quantize, tensor, weights


def permute(src, *, seed=44, bits=None):
    rng = np.random.default_rng(seed)
    for x in reversed(src):
        y = x[rng.permutation(len(x))][:, rng.permutation(x.shape[1])]
        if bits:
            top = 2 ** (bits - 1) - 1
            y = np.rint(y * (top / np.abs(y).max(axis=0))).astype("i1")
        yield y.T


def npy(arr):
    stream = io.BytesIO()
    np.save(stream, arr, allow_pickle=False)
    return stream.getvalue()


def zipped(items):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, mode="w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in items:
            z.writestr(name, data)
    return stream.getvalue()


def block_model(src, *, zero=True, short=False):
    # ONNX Runtime stores B transposed in blocks and packs the low nibble first.
    graph = bytearray()
    for i, arr in enumerate(src):
        k, n = arr.shape
        block = 32
        padded = np.pad(arr.T, ((0, 0), (0, -k % block))).reshape(n, -1, block)
        scales = np.abs(padded).max(axis=2) / 7
        codes = (np.rint(padded / scales[:, :, None]) + 8).astype("u1")
        packed = codes[:, :, 0::2] | (codes[:, :, 1::2] << 4)
        names = [f"b{i}".encode(), f"s{i}".encode(), f"z{i}".encode()]
        inputs = [b"x", *names[: 3 if zero else 2]]
        node = b"".join(field(1, x) for x in inputs)
        node += field(4, b"MatMulNBits") + field(7, b"com.microsoft")
        for name, number in ((b"K", k), (b"N", n), (b"block_size", block), (b"bits", 4)):
            node += field(5, field(1, name) + field(3, number))
        graph.extend(field(1, node))
        z = np.full((n, (scales.shape[1] + 1) // 2), 0x88, dtype="u1")
        for name, kind, values in zip(names, (2, 1, 2), (packed, scales, z), strict=True):
            if name == names[2] and not zero:
                continue
            if name == names[1] and short:
                values = values[1:]
            graph.extend(field(5, field(8, name) + tensor(values.shape, kind, field(9, values.tobytes()))))
    return field(1, 9) + field(7, graph)


class ChannelTests(SimpleTestCase):
    def test_convolution_kernel_layouts_and_singleton_axes(self):
        rng = np.random.default_rng(450)
        src = [rng.normal(size=(48, 32, 3, 3)).astype("f") for _ in range(5)]
        original = weights(src)
        for axes in ((2, 3, 1, 0), (0, 2, 3, 1)):
            variant = weights([x.transpose(axes).astype("e") for x in src])
            score, _ = compare_weights(original, variant)
            self.assertGreater(score, 0.95)
        matrices_2d = matrices(48)
        with_axes = [x.T[None, :, :, None] for x in matrices_2d]
        self.assertGreater(compare_weights(weights(matrices_2d), weights(with_axes))[0], 0.95)

    def test_independent_axis_permutations_and_quantization(self):
        src = matrices(451, 12)
        a = weights(src)
        for bits in (None, 8, 4):
            with self.subTest(bits=bits):
                b = weights(list(permute(src, bits=bits)))
                score, detail = compare_weights(a, b)
                self.assertGreater(score, 0.85)
                self.assertLess(score, 1.0)
                self.assertEqual(compare_weights(b, a), (score, detail))
                self.assertIn(detail["basis"], ("channel", "coarse"))
                self.assertGreaterEqual(detail["matrix"]["hits"], 10)
                self.assertTrue(set(terms({"weights": a})) & set(terms({"weights": b})))

    def test_same_distributions_and_a_small_shared_subset(self):
        for seed in (263, 377, 826):
            src, independent = matrices(seed, 12), matrices(seed + 1, 12)
            original = weights(src)
            for negative in [independent, [np.maximum(x, 0) for x in independent]]:
                score, _ = compare_weights(original, weights(negative))
                self.assertLess(score or 0.0, 0.1)
            part = weights([*permute(src[:4]), *independent[4:]])
            score, detail = compare_weights(original, part)
            self.assertGreater(score, 0.2)
            self.assertLess(score, 0.5)
            self.assertEqual(detail["matrix"]["hits"], 4)

    def test_unequal_bundles_preserve_model_boundaries_and_limits(self):
        src = matrices(993, 12)

        def bundle(seed, common):
            entries = [(f"file{i}", network(matrices(seed + i, 32))) for i in range(6)]
            entries.append(("smaller", network(common)))
            f = extract(entries)
            self.assertEqual(f, decode(encode(f)))
            self.assertEqual(f, extract(reversed(entries)))
            self.assertEqual(len(f["weights"]["layer"]), layers.LIMIT * layers.STRIDE)
            self.assertLessEqual(len(list(terms(f))), 224 + 128 * 3 + 14)
            return f

        a = bundle(402, src)
        b = bundle(702, quantize(src))
        self.assertTrue(set(terms(a)) & set(terms(b)))
        ref = compare(a, b)
        self.assertEqual(ref, compare(b, a))
        self.assertGreater(ref["weights"], 0.9)
        self.assertTrue(ref["evidence"]["weights"]["matrix"]["component"])
        self.assertLess(compare(a, bundle(802, matrices(727, 12)))["weights"] or 0, 0.1)

    def test_onnx_block_quantization_with_padding_and_zero_points(self):
        src = [arr[:83] for arr in matrices(99, 8)]
        for zero in (True, False):
            data = block_model(src, zero=zero)
            decoded = list(block_matrices(data))
            self.assertEqual(len(decoded), len(src))
            for (shape, values), x in zip(decoded, src, strict=True):
                restored = values.reshape(shape).T
                self.assertEqual(restored.shape, x.shape)
                self.assertLess(np.linalg.norm(restored - x) / np.linalg.norm(x), 0.15)
            score, _ = compare_weights(weights(src), extract([("blob", data)])["weights"])
            self.assertGreater(score, 0.8)
        with self.assertRaisesRegex(ValueError, "packed matrix layout"):
            list(block_matrices(block_model(src, short=True)))


class ContainerTests(SimpleTestCase):
    def test_numpy_big_endian_fortran_and_zip_wrapped_models(self):
        src = matrices(270)
        gold = weights(src)
        payload = zipped([(f"p{k}.npy", npy(np.asfortranarray(x.astype(">f4")))) for k, x in enumerate(src)])
        for data in (payload, zipped([("sub/network.onnx", network(src))])):
            artifact = extract([("no_extension", data)])["weights"]
            self.assertEqual(compare_weights(artifact, gold), (1.0, {"exact": True}))
        f = extract([("n", npy(src[0]))])
        self.assertEqual(compare_weights(f["weights"], weights(src[:1]))[0], 1)

    def test_independent_numbered_containers_and_byte_shards(self):
        src, other = matrices(401), matrices(402)
        parts = [("model.000", network(src)), ("model.001", network(other))]
        self.assertEqual(len(list(joined(parts))), 2)
        data = zipped([("a.npy", npy(src[0])), ("b.npy", npy(src[1]))])
        complete = extract([("net", data)])
        self.assertEqual(complete, extract([("net.2", data[315:]), ("net.1", data[:315])]))
        for block in (npy(src[0]), data):
            self.assertEqual(len(list(joined([("p-1", block), ("p-2", block)]))), 2)

    def test_no_pickle_and_no_path_extraction(self):
        raw = matrices(405)
        items = [("archive/data.pkl", b"opaque metadata")]
        items.extend((f"archive/data/{i}", arr.tobytes()) for i, arr in enumerate(raw))
        with patch("pickle.loads", side_effect=AssertionError), patch("numpy.load", side_effect=AssertionError):
            sparse = extract([("arbitrary.pt", zipped(items))])["weights"]
            score, detail = compare_weights(weights(raw), sparse)
            self.assertGreater(score, 0.95)
            self.assertFalse(detail.get("exact"))
            self.assertFalse(sparse["digests"])
            invalid = npy(raw[0]).replace(b"<f4", b"|O8")
            with self.assertRaises(ValueError):
                array(invalid)
            with self.assertRaises(ValueError):
                extract([("broken.npz", zipped([("x.npy", npy(raw[0])), ("../other.npy", invalid)]))])

    def test_zip_expansion_budget_and_truncation(self):
        body = zipped([("x.npy", npy(matrices(882)[0]))])
        with self.assertRaisesRegex(ValueError, "budget"), archive(body, 256):
            self.fail("oversized archive accepted")
        with self.assertRaises(ValueError):
            extract([("truncated", body[:-20])])
        with self.assertRaises(ValueError):
            array(npy(matrices(920)[0])[:-1])


class LookupTests(TestCase):
    def test_coarse_only_recall_and_conservative_display(self):
        src = matrices(823, 12)
        subject = release("Query", None, model=weights(list(permute(src, bits=4))))
        subject.profile.posting_set.exclude(term__startswith="q").delete()
        peer = reference("Packed", None, model=weights(src))
        self.assertIn(peer.pk, candidates(subject.profile))
        page = self.client.get("/similarity/", {"q": "Query", "component": "weights"})
        self.assertContains(page, "4 位精度")
        self.assertNotContains(page, "完整权重指纹相同")

    def test_channel_only_retrieval_and_weight_page(self):
        src = matrices(120, 14)
        subject = release("Probe", None, model=weights(list(permute(src, bits=8))))
        subject.profile.posting_set.exclude(term__startswith="u").delete()
        peer = reference("Permuted", None, model=weights(src))
        self.assertIn(peer.pk, candidates(subject.profile))
        self.assertIn(subject.profile.pk, candidates(peer))
        page = self.client.get("/similarity/", {"q": "Probe", "component": "weights"})
        self.assertContains(page, "按通道比较")
        self.assertContains(page, "Permuted")
        subject.refresh_from_db()
        self.assertTrue(subject.similar)
