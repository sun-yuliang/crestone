"""End-to-end tests for typed postings, cached evidence, and the public view."""

from hashlib import sha256
from threading import Event
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase

from .detection import REVISION
from .detection.index import candidates, compare, complete, persist, repair, save_pairs
from .ladder import claim
from .models import Comparison, Posting, StaticProfile, Version
from .projects import GOMOKU
from .similarity import backfill, executor
from .testing import activate, seed_book


def features(start=0, *, model=None):
    digest = sha256(str(start).encode()).hexdigest()
    return {
        "code": {"digest": digest, "sequence": list(range(start, start + 100))} if start is not None else {},
        "weights": model or {},
    }


def release(name, start, project=GOMOKU, *, model=None, **kwargs):
    v = activate(name, project, **kwargs)
    author = f"github:{v.engine.owner.github.pk}" if v.engine.owner_id else "official"
    p = persist(
        project=project, author=author, source=v.fingerprint, version=v, features=features(start, model=model)
    )
    complete(p)
    return v


def reference(name, start, *, label="Public", author=None, model=None):
    p = persist(
        project=GOMOKU,
        reference=name,
        label=label,
        author=author or f"ref:{name}",
        source="a" * 64,
        features=features(start, model=model),
    )
    complete(p)
    return p


def model(n, digest=None):
    return {
        "digests": [digest or f"{n:064x}"],
        "number": list(range(n, n + 100)),
        "shape": [],
        "chunk": list(range(n, n + 100)),
    }


class SimilarityTests(TestCase):
    def test_current_only_matches_all_history_grouped_per_engine_in_both_directions(self):
        old = release("Flint", 0)
        release("Flint", 1)
        rival = release("Flint", 21)
        release("Aster", 7, author="luna")
        subject = release("Aster", 0)
        official = release("cresto-hard", 2)
        release("cresto-hard", 30)
        easy = release("cresto-easy", 4)
        release("Jade", 15)
        release("Another competition", 0, "other")
        Version.objects.filter(pk=subject.pk).update(package="hidden-file.tar.gz")
        Version.objects.create(engine=subject.engine, status="crash", label="rejected-v4")
        subject.engine.owner.email = "private@example.test"
        subject.engine.owner.save()
        for lang, badge in (("zh", "历史"), ("en", "Past")):
            self.client.cookies["lang"] = lang
            page = self.client.get("/similarity/", {"q": "@luna", "history": "1"})
            (row,) = page.context["rows"]
            self.assertEqual(row, subject)
            self.assertContains(page, '<th scope="row">', count=1)
            self.assertContains(page, '<ol class="comparison-matches">', count=1)
            self.assertContains(page, '<li class="comparison-match', count=3)
            self.assertNotContains(page, "cresto-hard v")
            self.assertNotContains(page, "cresto-easy v")
            self.assertNotContains(page, "cresto-hard None")
            self.assertEqual([m["peer"].version for m in row.matches], [old, official, easy])
            self.assertContains(page, f'<span class="past-release">{badge}</span>', count=2)
            self.assertContains(page, f"engine={old.engine_id}&amp;version={old.pk}")
            for text in (
                "Another competition",
                "hidden-file",
                "rejected-v4",
                "private@example.test",
                old.profile.source,
                "/download/",
                'name="history"',
                "Show past releases",
                "显示历史版本",
                f"engine={rival.engine_id}&amp;version={rival.pk}",
                official.created.isoformat(),
            ):
                self.assertNotContains(page, text)
        self.assertFalse(Comparison.objects.filter(first__author="official", second__author="official").exists())
        rows = self.client.get("/similarity/").context["rows"]
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(v.pk == v.engine.active_id for v in rows))
        self.assertEqual([v.best for v in rows], sorted((v.best for v in rows), reverse=True))
        self.assertEqual(self.client.get("/similarity/?project=unknown").status_code, 404)
        self.assertEqual(self.client.post("/similarity/").status_code, 405)

    def test_references_exclude_same_author_and_never_compete(self):
        subject = release("Aster", 0, author="luna")
        reference("Own work", 0, author=subject.profile.author)
        reference("Rapfi", 2, label="AVX2")
        reference("Rapfi", 1, label="AVX512")
        reference("KataGomo", 4)
        page = self.client.get("/similarity/")
        (row,) = page.context["rows"]
        self.assertEqual([m["score"] for m in row.matches], [99, 96])
        self.assertContains(page, "开源参考")
        self.assertContains(page, "AVX512")
        self.assertNotContains(page, "Own work")
        self.assertNotContains(page, "AVX2")
        self.assertNotContains(page, "history=1")

    def test_strict_thresholds_and_max_without_rounding(self):
        v = release("Subject", 0)
        release("Half", 50)
        release("Eighty", 20)
        release("Above", 19)
        page = self.client.get("/similarity/?q=Subject")
        (row,) = page.context["rows"]
        self.assertEqual(
            [(round(m["score"], 8), m["review"], m["high"]) for m in row.matches],
            [(81, True, True), (80, True, False), (50, False, False)],
        )
        self.assertContains(page, "high-similarity", count=2)
        self.assertContains(page, "超过 80%")
        self.assertContains(page, "归一化指令序列")
        v.refresh_from_db()
        self.assertTrue(v.similar)
        a = features(1, model=model(0))
        b = features(100, model=model(0))
        self.assertEqual(compare(a, b)["score"], 1)
        self.assertAlmostEqual(compare(a, b)["code"], 0.01)
        self.assertIsNone(compare(a, features(None))["score"])

    def test_missing_failure_and_no_candidates_are_not_zero(self):
        activate("Missing")
        release("Short", None)
        release("Alone", 0)
        release("Other", 1000)
        with self.assertLogs("arena.similarity", level="WARNING"):
            self.assertEqual(backfill(GOMOKU), 0)
        page = self.client.get("/similarity/")
        for text in ("检测失败", "证据不足", "暂无可比版本"):
            self.assertContains(page, text)
        self.assertNotContains(page, "score-open")
        self.assertFalse(page.context["checking"])
        self.assertFalse(Comparison.objects.exists())
        self.assertEqual(backfill(GOMOKU), 0)

    def test_pagination_search_and_pending_recovery(self):
        self.assertContains(self.client.get("/similarity/"), "还没有通过验证")
        for i in range(12):
            activate(f"Quiet Stone {i}")
        activate("Quiet Stone 1")
        self.client.cookies["lang"] = "en"
        with patch("arena.similarity.enqueue") as submit, self.captureOnCommitCallbacks(execute=True):
            page = self.client.get("/similarity/", {"q": "quiet stone", "project": GOMOKU})
        submit.assert_called_once_with(GOMOKU)
        self.assertTrue(page.context["checking"])
        self.assertContains(page, "data-pending")
        self.assertContains(page, "q=quiet+stone")
        self.assertContains(page, "12 engines")
        self.assertContains(page, "page=2")
        page = self.client.get("/similarity/?page=2")
        self.assertEqual(len(page.context["rows"]), 2)
        self.assertContains(page, "Previous")
        self.assertContains(self.client.get("/similarity/?q=none"), "No matching")

    def test_separate_top_twenty_unlimited_exact_and_no_comparison_between_old_releases(self):
        # Build the gallery first. References never compare with other references.
        code = [reference(f"C{i}", i) for i in range(1, 24)]
        weight = [reference(f"W{i}", None, model=model(1000 * i)) for i in range(1, 24)]
        same = [reference(f"E{i}", 0) for i in range(25)]
        same_weight = [reference(f"M{i}", None, model=model(0)) for i in range(22)]
        self.assertFalse(Comparison.objects.exists())
        v = activate("Probe")
        w = model(0)
        w["chunk"] = [1000 * i for i in range(1, 24)]
        probe = persist(
            project=GOMOKU, version=v, author="probe", source=v.fingerprint, features=features(0, model=w)
        )
        ids = candidates(probe)
        self.assertEqual(len(ids), 87)
        self.assertTrue({p.pk for p in same + same_weight + code[:20]} <= ids)
        self.assertEqual(sum(p.pk in ids for p in weight), 20)
        self.assertEqual(complete(probe), 87)
        with patch("arena.detection.index.compare") as deep, patch("arena.similarity.scan") as extract:
            self.assertEqual(backfill(GOMOKU), 0)
            self.assertEqual(save_pairs(probe, ids), 0)
            extract.assert_not_called()
            deep.assert_not_called()
        self.assertEqual(Comparison.objects.count(), 87)
        self.assertEqual(Comparison.objects.filter(score=1.0).count(), 47)

    def test_late_reference_and_deleted_cache_repair_use_index(self):
        for i in range(23):
            release("Player", 10 + i)
        ref = reference("Added", 0)
        self.assertEqual(Comparison.objects.filter(second=ref).count(), 20)
        with patch("arena.detection.index.compare", wraps=compare) as deep:
            self.assertEqual(repair(GOMOKU, references_only=True), 3)
            self.assertEqual(repair(GOMOKU), 0)
            Comparison.objects.filter(second=ref, first__version__label="v5").delete()
            self.assertEqual(repair(GOMOKU), 1)
            self.assertEqual(deep.call_count, 4)

    def test_stale_source_cannot_rank_or_supply_evidence_for_another_release(self):
        release("Player", 0)
        other = release("Rival", 1)
        self.assertContains(self.client.get("/similarity/"), "score-open")
        Version.objects.filter(pk=other.pk).update(fingerprint="f" * 64)
        page = self.client.get("/similarity/")
        self.assertTrue(page.context["checking"])
        self.assertNotContains(page, "score-open")
        self.assertTrue(all(row.best == -1 for row in page.context["rows"]))

    def test_resume_after_extraction_and_revision_invalidation(self):
        release("Other", 0)
        v = activate("Subject")
        p = persist(project=GOMOKU, version=v, author="v", source=v.fingerprint, features=features(0))
        with patch("arena.similarity.scan") as extract:
            self.assertEqual(backfill(GOMOKU), 1)
            extract.assert_not_called()
        StaticProfile.objects.filter(pk=p.pk).update(revision=REVISION - 1)
        page = self.client.get("/similarity/")
        self.assertNotContains(page, "score-open")
        self.assertTrue(page.context["checking"])
        with self.assertLogs("arena.similarity", level="WARNING"):
            self.assertEqual(backfill(GOMOKU), 0)
        self.assertFalse(Posting.objects.filter(profile=p).exists())
        self.assertFalse(Comparison.objects.exists())
        self.assertFalse(Version.objects.filter(similar=True).exists())


class AsyncComparisonTests(TransactionTestCase):
    def test_publication_and_claim_do_not_wait_for_comparison(self):
        entered, release_worker = Event(), Event()
        seed_book(1)
        with patch("arena.similarity.enqueue"):
            release("One", 0)
        executor.submit(lambda: None).result(timeout=5)

        def blocked(project):
            entered.set()
            release_worker.wait(10)
            with self.assertLogs("arena.similarity", level="WARNING"):
                backfill(project)

        with patch("arena.similarity.backfill", side_effect=blocked):
            try:
                version = activate("Two")
                self.assertTrue(entered.wait(3))
                self.assertEqual(claim(1).second_id, version.pk)
                self.assertFalse(Comparison.objects.exists())
            finally:
                release_worker.set()
                executor.submit(lambda: None).result(timeout=5)
        self.assertFalse(Version.objects.filter(similarity_ready=False).exists())
