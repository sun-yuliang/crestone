import io
import json
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connections, transaction
from django.test import (
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.utils import timezone

from .github import account_for
from .ladder import claim, settle
from .models import Engine, Game, Job, Opening, Version
from .openings import FORMAT, opening_id, read_book
from .projects import GOMOKU
from .submissions import SubmissionError, enqueue
from .templatetags.ui import notation, point_name
from .testing import (
    activate,
    position,
    queue_update,
    sample_game,
    seed_book,
    validation,
)


def report(job, black):
    return settle(job.pk, str(job.lease), {"black": black, "game": sample_game(job.opening.moves)})


class OpeningTests(TestCase):
    def test_display_notation_preserves_protocol_coordinates(self):
        points = [[8, 8], [7, 7]]
        self.assertEqual(notation(points), "I7H8")
        self.assertEqual(points, [[8, 8], [7, 7]])
        self.assertEqual(notation([(0, 14), (14, 14), (0, 0), (14, 0)]), "A1O1A15O15")
        self.assertEqual(len({point_name((x, y)) for x in range(15) for y in range(15)}), 225)

    def load(self, *rows, **kwargs):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "book.json"
            path.write_text(json.dumps({"format": FORMAT, "project": GOMOKU, "openings": rows}))
            call_command("import_openings", str(path), stdout=io.StringIO(), **kwargs)

    def test_stable_id_and_symmetric_duplicates(self):
        moves = [[7, 7], [8, 7], [9, 6], [7, 5]]
        key = opening_id(GOMOKU, moves)
        self.assertNotEqual(key, opening_id("other", moves))
        for equivalent in (
            [[14 - y, x] for x, y in moves],
            [[14 - x, y] for x, y in moves],
            [moves[i] for i in (2, 1, 0, 3)],
            [moves[i] for i in (1, 0, 3, 2)],
        ):
            self.assertEqual(key, opening_id(GOMOKU, equivalent))
            with self.assertRaisesMessage(CommandError, "Duplicate"):
                self.load(
                    {"id": key, "moves": moves, "black_score": 0.45},
                    {"id": key, "moves": equivalent, "black_score": 0.55},
                )

    def test_import_is_atomic_and_idempotent(self):
        a, b = position(1), position(2)
        a["black_score"], b["black_score"] = 0.45, 0.55
        self.load(a, b, dry_run=True)
        self.assertFalse(Opening.objects.exists())
        self.load(a, b)
        self.load(b, a)
        self.assertEqual(Opening.objects.count(), 2)
        self.load(a, replace=True)
        self.assertEqual(Opening.objects.get(active=True).pk, a["id"])
        self.load(b)
        self.assertEqual(Opening.objects.filter(active=True).count(), 2)
        with self.assertRaisesMessage(CommandError, "Cannot change"):
            self.load(dict(a, moves=[[14 - x, y] for x, y in a["moves"]]))
        for invalid in (
            dict(a, id=b["id"]),
            dict(a, black_score=0.551),
            dict(a, black_score=0.449),
            dict(a, moves=[[0, 0], [0, 0]]),
            dict(a, moves=[[15, 1]]),
            dict(a, moves=[[True, 0]]),
            dict(a, moves=[]),
            dict(a, moves=[[i // 2, i % 2] for i in range(9)]),
        ):
            with self.assertRaises(CommandError):
                self.load(position(3), invalid, replace=True)
        self.assertEqual(Opening.objects.filter(active=True).count(), 2)
        self.assertFalse(Opening.objects.filter(pk=position(3)["id"]).exists())
        with self.assertRaises(ValueError):
            read_book({"format": FORMAT, "project": "unknown", "openings": [a]})

    def test_retirement_does_not_reset_or_strand_pairs(self):
        a, b = activate("A"), activate("B")
        self.assertIsNone(claim(1))
        self.load(position(0))
        job = claim(1)
        self.assertEqual(report(job, a.pk), 200)
        self.load(position(1), replace=True)
        other = claim(1)
        self.assertEqual(other.pk, job.pk)
        self.assertEqual(report(other, b.pk), 200)
        self.load(position(0))
        remaining = claim(1)
        self.assertEqual(remaining.opening_id, position(1)["id"])
        self.assertIsNone(claim(2))


@override_settings(ADMIN_GITHUB_ID="937", WORKER_TOKEN="worker-test")
class LibraryTests(TestCase):
    def setUp(self):
        seed_book(3)
        self.key = position(2)["id"]
        self.url = f"/openings/?project={GOMOKU}&id={self.key}"

    def test_no_access_by_handle_staff_flag_or_static_url(self):
        for user in (None, User.objects.create_superuser("admin"), account_for(12, "admin")):
            if user:
                self.client.force_login(user)
                self.assertNotContains(self.client.get("/profile/"), "/openings/")
            for url in ("/openings/", self.url):
                denied = self.client.get(url)
                self.assertNotContains(denied, self.key, status_code=403)
            for url in ("/", "/rules/", "/games/"):
                page = self.client.get(url)
                self.assertNotContains(page, "/openings/")
                self.assertNotContains(page, self.key)
            self.assertEqual(self.client.post("/queue/claim/").status_code, 403)
        for name in ("gomoku-freestyle.json", "openings/gomoku-freestyle.json", "sampling.json"):
            self.assertIsNone(finders.find(name))
            self.assertEqual(self.client.get("/static/" + name).status_code, 404)

    def test_administration_groups_private_navigation(self):
        self.client.force_login(account_for(937, "admin"))
        for lang, labels in (
            ("zh", "天梯 战绩 人机 引擎 提交 查重 规则 论坛 管理"),
            ("en", "Ladder Results Play Engines Submit Similarity Rules Forum Admin"),
        ):
            self.client.cookies["lang"] = lang
            for path in ("/", "/rules/", "/games/", "/profile/", "/similarity/", self.url, "/admin/"):
                page = self.client.get(path)
                nav = page.content.decode().split('<nav class="primary-nav"', 1)[1].split("</nav>", 1)[0]
                links = nav.split('<a href="')[1:]
                self.assertEqual(
                    [link.split("</svg>")[1].split("</a>")[0].strip() for link in links], labels.split()
                )
                order = (
                    "/",
                    "/games/",
                    "/play/",
                    "/studio/",
                    "/guide/",
                    "/similarity/",
                    "/rules/",
                    "/forum/",
                    "/admin/",
                )
                self.assertEqual(
                    [link.split('"')[0] for link in links], [f"{url}?project={GOMOKU}" for url in order]
                )
                admin_page = path in (self.url, "/admin/")
                self.assertEqual('aria-current="page"' in links[-1], admin_page)
                if admin_page:
                    tabs = page.content.decode().split('<nav class="section-nav"', 1)[1].split("</nav>", 1)[0]
                    self.assertIn("/openings/", tabs)
                    self.assertIn("/admin/", tabs)
                    current = "openings" if path == self.url else "admin"
                    self.assertIn(f'/{current}/?project={GOMOKU}" aria-current="page"', tabs)

    def test_public_rules_count_only_active_project_openings(self):
        Opening.objects.create(project="other", **position(4))
        Opening.objects.filter(pk=self.key).update(active=False)
        for lang, count, limit in (("zh", "2 个平衡开局", "4 局"), ("en", "2 balanced openings", "4 games")):
            self.client.cookies["lang"] = lang
            page = self.client.get("/rules/")
            for value in (count, limit, "45%", "55%"):
                self.assertContains(page, value)
            self.assertNotContains(page, "/openings/")
            self.assertNotContains(page, self.key)
        spec = self.client.get("/agent.txt")
        self.assertContains(spec, "2 balanced openings")
        self.assertContains(spec, "4 games")
        self.assertNotContains(spec, self.key)
        Opening.objects.filter(project=GOMOKU).update(active=False)
        for path in ("/rules/", "/agent.txt"):
            self.assertContains(self.client.get(path), "New matches are paused")

    def test_all_openings_share_one_selector(self):
        self.client.force_login(account_for(937, "admin"))
        Opening.objects.bulk_create([Opening(project=GOMOKU, **position(i)) for i in range(3, 50)])
        page = self.client.get(self.url)
        self.assertContains(page, 'class="book-index"', count=1)
        self.assertNotContains(page, 'class="book-groups"')
        selector = page.content.decode().split('class="book-index"')[1].split("</nav>")[0]
        self.assertEqual(selector.count("<a href="), 50)
        self.assertEqual(selector.count('aria-current="page"'), 1)

    def test_immutable_github_identity_and_read_only_board(self):
        admin = account_for(937, "admin")
        self.client.force_login(admin)
        self.assertNotContains(self.client.get("/profile/"), "/openings/")
        account_for(937, "renamed")
        for lang, title in (("zh", "对战开局库"), ("en", "Match openings")):
            self.client.cookies["lang"] = lang
            response = self.client.get(self.url)
            self.assertContains(response, title)
            self.assertContains(response, "黑胜率" if lang == "zh" else "Black win rate")
            self.assertContains(response, 'class="piece"', count=3)
            self.assertContains(response, 'transform="translate(3 1)"')
            self.assertContains(response, "<span>A15</span><span>B15</span><span>D14</span>")
            self.assertNotContains(response, 'class="last-mark"')
            self.assertNotContains(response, "feTurbulence")
            svg = response.content.decode().split('<svg class="board"', 1)[1].split("</svg>", 1)[0]
            grid = ET.fromstring("<svg" + svg + "</svg>").find(".//g[@class='grid']")
            labels = grid.findall("text")
            columns = {int(t.get("x")): t.text for t in labels if float(t.get("y")) > 14}
            rows = {int(t.get("y")): t.text for t in labels if float(t.get("x")) < 0}
            self.assertEqual(columns, dict(enumerate("ABCDEFGHIJKLMNO")))
            self.assertEqual(rows, {y: str(15 - y) for y in range(15)})
            self.assertContains(response, self.key)
            self.assertEqual(response.context["limit"], 6)
            self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.post(self.url).status_code, 405)
        self.assertEqual(self.client.get("/openings/?id=missing").status_code, 404)
        self.assertEqual(self.client.get("/openings/?project=unknown").status_code, 404)
        self.assertEqual(self.client.post("/queue/claim/").status_code, 403)
        with self.settings(ADMIN_GITHUB_ID=""):
            self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(account_for(12, "admin"))
        self.assertEqual(self.client.get(self.url).status_code, 403)


@override_settings(WORKER_TOKEN="worker-test")
class PairingTests(TestCase):
    def setUp(self):
        self.a, self.b = activate("A"), activate("B")
        self.enterContext(patch("arena.api.shutil.disk_usage", return_value=Mock(free=8 << 30)))

    def post(self, path="claim", **data):
        lease = data.pop("lease", "")
        return self.client.post(
            f"/queue/{path}/",
            data,
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer worker-test",
            HTTP_X_LEASE=lease,
        )

    def test_drain_finishes_both_colors_then_resumes_matches_and_validation(self):
        seed_book(3)
        job = claim(1)
        candidate = Version.objects.create(engine=self.a.engine)
        validation_job = Job.objects.create(first=candidate)
        with TemporaryDirectory() as tmp, self.settings(QUEUE_DRAIN_FILE=Path(tmp) / "queue-drain"):
            marker = Path(tmp) / "queue-drain"
            marker.touch()
            self.assertIsNone(claim(0))
            self.assertIsNone(claim(2))
            reply = self.post(
                f"{job.pk}/result",
                lease=str(job.lease),
                black=self.a.pk,
                game=sample_game(job.opening.moves),
                refill=True,
            )
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.json()["id"], job.pk)
            self.assertEqual(reply.json()["black"], self.b.pk)
            finish = self.post(
                f"{job.pk}/result",
                lease=reply.json()["lease"],
                black=self.b.pk,
                game=sample_game(job.opening.moves),
                refill=True,
            )
            self.assertEqual(finish.status_code, 204)
            self.assertEqual(version_games(self.a), 2)
            self.assertEqual(version_games(self.b), 2)
            self.assertIsNone(claim(1, resume=True))
            self.assertEqual(Job.objects.filter(finished=None).get(), validation_job)
            marker.unlink()
            self.assertEqual(claim(0).pk, validation_job.pk)
            self.assertNotEqual(claim(1).pk, job.pk)

    def test_50_openings_100_games_and_fresh_version(self):
        seed_book(50)
        self.assertEqual(self.post(slot=1).status_code, 400)
        self.assertEqual(self.post(protocol=2, slot=1).status_code, 400)
        self.assertEqual(self.post(protocol=4, slot=1).status_code, 400)
        response = self.post(protocol=5, slot=1)
        seen = set()
        previous = None
        for i in range(100):
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            data = response.json()
            self.assertNotIn("black_score", data)
            key = data["opening_id"]
            self.assertEqual(key, opening_id(GOMOKU, data["opening"]))
            self.assertNotIn((key, data["black"]), seen)
            seen.add((key, data["black"]))
            if i % 2:
                self.assertEqual((data["id"], key), previous)
            previous = data["id"], key
            response = self.post(
                f"{data['id']}/result",
                lease=data["lease"],
                game=sample_game(data["opening"]),
                black=data["black"],
                refill=True,
            )
        self.assertEqual(response.status_code, 204)
        self.assertIsNone(claim(2))
        self.assertEqual(Game.objects.count(), 100)
        self.assertEqual(Job.objects.filter(finished__isnull=False).count(), 50)
        self.a.refresh_from_db()
        self.assertEqual(self.a.draws, 100)
        self.assertEqual({key for key, _ in seen}, set(Opening.objects.values_list("pk", flat=True)))
        replacement = activate("A")
        fresh = claim(1)
        self.assertEqual((fresh.first_id, fresh.second_id), (self.b.pk, replacement.pk))
        self.assertIn((fresh.opening_id, self.a.pk), seen)

    def test_exhausted_pair_does_not_block_other_opponents_or_book_growth(self):
        seed_book(1)
        activate("C")
        jobs = [claim(i) for i in range(1, 4)]
        self.assertEqual(len({(j.first_id, j.second_id) for j in jobs}), 3)
        self.assertIsNone(claim(4))
        Opening.objects.create(project=GOMOKU, **position(2))
        self.assertEqual(claim(4).opening_id, position(2)["id"])
        self.assertIsNone(claim(5, project="other"))

    def test_storage_failure_leaves_unplayed_color_available(self):
        seed_book(1)
        first = claim(1)
        self.assertEqual(report(first, self.a.pk), 200)
        with patch("arena.api.shutil.disk_usage", side_effect=FileNotFoundError):
            self.assertEqual(self.post(protocol=5, slot=1).status_code, 204)
        resumed = self.post(protocol=5, slot=1).json()
        self.assertEqual((resumed["id"], resumed["black"]), (first.pk, self.b.pk))

    def test_book_is_scoped_to_project(self):
        activate("Other A", "other")
        activate("Other B", "other")
        seed_book(1)
        self.assertIsNone(claim(2, project="other"))
        self.assertEqual(claim(1).opening.project, GOMOKU)

    def test_reservations_remain_unique_outside_recent_window(self):
        seed_book(99)
        positions = list(Opening.objects.order_by("id"))
        Job.objects.bulk_create(
            [Job(first=self.a, second=self.b, opening=p, finished=timezone.now()) for p in positions[:-1]]
        )
        self.assertEqual(claim(1).opening_id, positions[-1].pk)
        self.assertIsNone(claim(2))

    def test_database_rejects_reversed_or_duplicate_reservations(self):
        seed_book(1)
        job = claim(1)
        for a, b in [(self.a, self.b), (self.b, self.a), (self.a, self.a)]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                Job.objects.create(first=a, second=b, opening_id=job.opening_id)

    def test_expiry_after_first_game_and_replacement_mid_pair(self):
        seed_book(2)
        job = claim(1)
        self.assertEqual(report(job, self.a.pk), 200)
        self.assertEqual(version_games(self.a), 0)
        pending = claim(1)
        self.assertEqual(job.pk, pending.pk)
        pending.expires = timezone.now()
        pending.save(update_fields=["expires"])
        replacement = activate("A")
        resumed = self.post(protocol=5, slot=3).json()
        self.assertNotEqual(resumed["id"], job.pk)
        self.assertEqual(resumed["black"], self.b.pk)
        self.assertEqual(resumed["versions"], [self.b.pk, replacement.pk])
        self.assertEqual(report(pending, self.b.pk), 409)
        self.assertEqual(version_games(self.a), 1)
        self.assertEqual(version_games(self.b), 1)
        self.assertEqual(version_games(replacement), 0)
        self.assertEqual(Game.objects.count(), 1)
        self.assertNotContains(self.client.get("/games/"), job.opening_id)
        self.assertEqual(claim(1).second_id, replacement.pk)

    def test_publication_cancels_running_waiting_and_return_games_only_for_old_version(self):
        seed_book(6)
        active, returning = claim(1), claim(2)
        self.assertEqual(report(returning, self.a.pk), 200)
        returning = claim(2)
        free = Opening.objects.exclude(pk__in=[active.opening_id, returning.opening_id]).first()
        queued = Job.objects.create(first=self.a, second=self.b, opening=free)
        other = activate("C")
        unrelated = Job.objects.create(first=self.b, second=other, opening=free)
        for outcome in ("crash", "passed"):
            update = queue_update(self.a)
            check = claim(0)
            reply = self.post(f"{check.pk}/result", lease=str(check.lease), **validation(check, outcome))
            self.assertEqual(reply.status_code, 200)
            if outcome == "crash":
                self.assertNotIn("X-Retired-Version", reply)
                self.assertEqual(Job.objects.filter(finished=None).count(), 4)
            else:
                self.assertEqual(reply["X-Retired-Version"], str(self.a.pk))
        self.assertFalse(Job.objects.filter(pk__in=[active.pk, queued.pk]).exists())
        self.assertTrue(Job.objects.filter(pk=unrelated.pk, finished=None).exists())
        replacement = Job.objects.get(slot=1, finished=None)
        self.assertLess(replacement.first_id, replacement.second_id)
        self.assertTrue({replacement.first_id, replacement.second_id} <= {self.b.pk, other.pk, update.pk})
        self.assertIsNone(replacement.lease)
        self.assertEqual(claim(1).pk, replacement.pk)
        self.assertEqual(report(active, self.a.pk), 409)
        self.assertEqual(report(returning, self.b.pk), 409)
        returning.refresh_from_db()
        self.assertIsNotNone(returning.finished)
        self.assertIsNone(returning.lease)
        self.assertEqual(Game.objects.count(), 1)
        self.assertEqual(version_games(self.a), 1)
        self.assertEqual(version_games(self.b), 1)
        self.assertEqual(self.client.get("/").context["total"], 0)
        self.assertEqual(self.client.get("/games/").context["games"].paginator.count, 1)

    def test_first_leg_persists_if_refill_fails(self):
        seed_book(1)
        job = claim(1)
        with patch("arena.api.assignment", side_effect=OSError), self.assertRaises(OSError):
            self.post(
                f"{job.pk}/result",
                lease=str(job.lease),
                game=sample_game(job.opening.moves),
                black=self.a.pk,
                refill=True,
            )
        self.assertIsNone(claim(2))
        resumed = self.post(protocol=5, slot=1, resume=True).json()
        self.assertEqual(resumed["black"], self.b.pk)
        self.assertEqual(report(job, self.a.pk), 409)
        self.assertEqual(Game.objects.count(), 1)

    def test_each_slot_finishes_its_opening_and_history_orders_individual_games(self):
        seed_book(3)
        first, second = claim(1), claim(2)
        self.assertEqual(report(first, self.a.pk), 200)
        self.assertEqual(report(second, self.a.pk), 200)
        third = claim(3)
        self.assertNotIn(third.opening_id, [first.opening_id, second.opening_id])
        self.assertIsNone(claim(4))
        for original in (first, second):
            returned = self.post(protocol=5, slot=original.slot).json()
            self.assertEqual(returned["id"], original.pk)
            self.assertEqual(returned["opening_id"], original.opening_id)
            self.assertEqual(returned["black"], self.b.pk)
            self.assertNotEqual(returned["lease"], str(original.lease))
            self.assertEqual(
                self.post(
                    f"{original.pk}/result",
                    lease=returned["lease"],
                    game=sample_game(returned["opening"]),
                    black=self.b.pk,
                ).status_code,
                200,
            )
        page = self.client.get("/games/")
        self.assertEqual(
            [game.job_id for game in page.context["games"]], [second.pk, first.pk, second.pk, first.pk]
        )


def version_games(version):
    version.refresh_from_db()
    return version.games


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentPairingTests(TransactionTestCase):
    def setUp(self):
        # Isolate queue races from the independently tested background worker.
        self.enterContext(patch("arena.similarity.enqueue"))

    def race(self, calls):
        barrier = Barrier(len(calls))

        def run(call):
            try:
                barrier.wait(timeout=10)
                return call()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            return list(pool.map(run, calls))

    def test_parallel_first_submissions_save_one_file_and_one_job(self):
        user = account_for(204, "author")
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=folder))

        def submit():
            try:
                enqueue(SimpleUploadedFile("entry.tar.gz", b"test"), user=user, project=GOMOKU)
                return 201
            except SubmissionError as exc:
                return exc.status

        self.assertCountEqual(self.race([submit, submit, submit]), [201, 409, 409])
        self.assertEqual(Engine.objects.count(), 1)
        self.assertEqual(Job.objects.get().first, Version.objects.get())
        self.assertEqual(len(list(folder.iterdir())), 1)

    def test_parallel_slots_reclaim_and_settle_once(self):
        a, b = activate("A"), activate("B")
        seed_book(3)
        claims = self.race([lambda s=s: claim(s) for s in [1, 1, 2, 3, 4]])
        jobs = [j for j in claims if j]
        self.assertEqual(len(jobs), 3)
        self.assertEqual(len({j.opening_id for j in jobs}), 3)
        self.assertEqual(len({j.slot for j in jobs}), 3)
        results = self.race([lambda j=j: report(j, a.pk) for j in jobs * 2])
        self.assertCountEqual(results, [200, 409] * 3)
        self.assertIsNone(claim(5))
        Job.objects.filter(finished=None).update(expires=timezone.now())
        pending = self.race([lambda s=s: claim(s) for s in (5, 6, 7)])
        self.assertEqual({j.pk for j in pending}, {j.pk for j in jobs})
        results = self.race([lambda j=j: report(j, b.pk) for j in pending * 2])
        self.assertCountEqual(results, [200, 409] * 3)
        self.assertEqual(version_games(a), 6)
        self.assertEqual(version_games(b), 6)
        self.assertIsNone(claim(1))

    def test_publication_races_result_and_claim(self):
        seed_book(6)
        a, b = activate("A"), activate("B")
        first, second = claim(1), claim(2)
        self.assertEqual(report(first, a.pk), 200)
        returning = claim(1)
        candidate = queue_update(a)
        check = claim(0)
        passed, late, other, _ = self.race(
            [
                lambda: settle(check.pk, str(check.lease), validation(check)),
                lambda: report(returning, b.pk),
                lambda: report(second, a.pk),
                lambda: claim(3),
            ]
        )
        self.assertEqual(passed, 200)
        self.assertIn(late, (200, 409))
        self.assertIn(other, (200, 409))
        expected = 1 + (late == 200) + (other == 200)
        self.assertFalse(Job.objects.filter(finished=None, first=a).exists())
        self.assertEqual(Game.objects.count(), expected)
        self.assertEqual(version_games(a), expected)
        self.assertEqual(version_games(b), expected)
        self.assertEqual(version_games(candidate), 0)
        self.assertFalse(Engine.objects.exclude(rating=1500).exists())
        self.assertEqual(claim(1).second_id, candidate.pk)
        self.assertEqual(report(returning, b.pk), 409)
