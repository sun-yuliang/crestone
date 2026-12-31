import io
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .ladder import claim, settle
from .models import Engine, Game, GitHubAccount, Job, Opening, Version
from .openings import opening_id
from .projects import GOMOKU, PROJECTS, Project
from .testing import sample_game, validation


class LadderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for x in range(8):
            moves = [[0, 0], [x, 1], [3, 4]]
            Opening.objects.create(pk=opening_id(GOMOKU, moves), moves=moves, project=GOMOKU, black_score=0.5)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=Path(folder.name)))
        self.owner = self.sign_in("author", 1)

    def sign_in(self, name, uid):
        user = User.objects.create_user(name)
        GitHubAccount.objects.create(user=user, login=name, github_id=uid)
        self.client.force_login(user)
        return user

    def set_name(self, name, project=GOMOKU):
        return self.client.post(f"/profile/?project={project}", {"engine_name": name})

    def submit(self, **fields):
        return self.client.post(
            "/submit/",
            {
                "package": SimpleUploadedFile("run.tar.gz", b"private"),
                **fields,
            },
        )

    def activate(self, name):
        self.assertEqual(self.set_name(name).status_code, 302)
        self.assertEqual(self.submit().status_code, 201)
        job = claim(0)
        self.assertEqual(settle(job.pk, str(job.lease), validation(job)), 200)
        return Engine.objects.get(name=name)

    def test_empty_ladder_and_filter(self):
        page = self.client.get("/")
        self.assertContains(page, "天梯对局")
        self.assertNotContains(page, "AI 引擎对战")
        self.assertContains(page, 'id="broadcast-card"', count=1)
        self.assertContains(page, "用 AI Agent 参赛")
        self.assertContains(page, "平均步时")
        self.assertContains(page, f'href="/rules/?project={GOMOKU}"')
        self.assertContains(page, f"/studio/?project={GOMOKU}")
        self.assertContains(page, 'class="search-box" hidden')
        self.activate("First")
        self.client.cookies["lang"] = "en"
        page = self.client.get("/")
        self.assertContains(page, "Ladder games")
        self.assertContains(page, "Avg. <span>per move</span>")
        self.assertContains(page, "Enter with an AI Agent")
        self.assertContains(page, 'id="ladder-search"', count=1)
        self.assertContains(page, 'id="ranking"', count=1)
        self.assertContains(page, "No matching engines or authors.")

    def test_studio_links_to_the_guide_for_the_selected_competition(self):
        for lang, label in [
            ("zh", "AI Agent 提示词和打包示例"),
            ("en", "AI Agent instructions and packaging example"),
        ]:
            self.client.cookies["lang"] = lang
            studio = self.client.get(f"/studio/?project={GOMOKU}")
            self.assertContains(studio, f'<a href="/guide/?project={GOMOKU}">{label} ↗</a>', html=True)

    def test_submission_pages_keep_newest_first_and_bound_navigation(self):
        engine = self.activate("First")
        self.assertNotContains(self.client.get("/studio/"), 'class="submission-pages"')
        Version.objects.bulk_create([Version(engine=engine, status="timeout") for _ in range(110)])
        page = self.client.get("/studio/?page=6")
        self.assertContains(page, "第 51–60 条，共 111 条")
        self.assertContains(page, 'class="submission-pages"', count=2)
        self.assertContains(page, "page=12#submissions")
        self.assertNotContains(page, "page=9#submissions")
        self.assertEqual(list(page.context["versions"]), list(engine.versions.all()[50:60]))
        last = self.client.get("/studio/?page=999")
        self.assertContains(last, f"/download/{engine.active_id}/")
        self.assertContains(last, "page=1#submissions")

    def test_profile_name_and_ladder_identity(self):
        self.owner.first_name = "Old nickname"
        self.owner.save()
        self.assertNotContains(self.client.get("/profile/"), 'name="display"')
        self.assertNotContains(self.client.get("/studio/"), 'name="name"')
        self.assertEqual(self.set_name("First").status_code, 302)
        self.assertFalse(Version.objects.exists())
        self.assertContains(self.client.get("/studio/"), "First")
        self.assertEqual(self.submit(name="Injected").status_code, 201)
        job = claim(0)
        self.assertEqual(settle(job.pk, str(job.lease), validation(job)), 200)
        engine = Engine.objects.get(name="First")
        self.assertEqual(self.set_name("Updated").status_code, 302)
        updated = Engine.objects.get(name="Updated")
        self.assertEqual(
            (updated.pk, updated.active_id, updated.rating), (engine.pk, engine.active_id, engine.rating)
        )
        page = self.client.get("/")
        for text in ("Updated", "author", "v1", "data-relative", updated.active.created.isoformat()):
            self.assertContains(page, text)
        self.assertNotContains(page, "Old nickname")
        self.sign_in("other", 2)
        self.assertContains(self.set_name("updated"), "同名引擎")
        self.assertEqual(Engine.objects.count(), 1)

    def test_missing_packages_and_invalid_identifiers(self):
        engine = self.activate("One")
        Path(engine.active.package.path).unlink()
        self.assertEqual(self.client.get(f"/download/{engine.active_id}/").status_code, 503)
        for route in ("games", "engine", "author", "download"):
            self.assertEqual(self.client.get(f"/{route}/{'9' * 20}/").status_code, 404)
        self.assertEqual(self.client.get("/games/?q=One%00").status_code, 200)

    def test_package_and_report_are_private(self):
        engine = self.activate("One")
        url = f"/download/{engine.active_id}/"
        other = self.sign_in("guest", 2)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get("/studio/"), "One")
        self.assertEqual(self.submit(engine=engine.pk).status_code, 404)
        engine.members.add(other)
        self.assertNotContains(self.client.get("/studio/"), "One")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.submit(engine=engine.pk).status_code, 404)
        self.assertNotContains(self.client.get(f"/author/{other.pk}/"), "One")
        self.client.force_login(self.owner)
        self.assertEqual(b"".join(self.client.get(url).streaming_content), b"private")
        self.assertEqual(self.client.post("/profile/", {"engine": engine.pk, "member": "guest"}).status_code, 400)
        self.assertEqual(self.client.post("/queue/claim/").status_code, 403)

    @patch.dict(PROJECTS, {"second": Project("second", "测试项目", "Test competition")})
    def test_global_login_and_separate_competitions(self):
        first = self.activate("One")
        self.assertEqual(self.submit(project="second", engine=first.pk).status_code, 404)
        self.assertEqual(self.set_name("One", project="second").status_code, 302)
        self.assertEqual(self.submit(project="second").status_code, 201)
        self.assertEqual(self.submit(project="second").status_code, 409)
        self.assertEqual(self.submit(project="unknown").status_code, 400)
        self.assertIsNone(claim(0))
        check = claim(0, project="second")
        self.assertEqual(settle(check.pk, str(check.lease), validation(check)), 200)
        self.assertIsNone(claim(1))
        self.assertIsNone(claim(1, project="second"))
        other = Engine.objects.get(project="second")
        self.assertEqual(first.owner, other.owner)
        self.assertEqual(User.objects.count(), 1)
        for path in ("/", "/games/", "/guide/", "/rules/", "/studio/"):
            page = self.client.get(path + "?project=second")
            self.assertContains(page, '<details class="project-picker">')
            self.assertContains(page, f'<a href="{path}?project=second" aria-current="true">')
            self.assertContains(page, f'<a href="{path}?project={GOMOKU}">')
            self.assertContains(page, "五子棋 · 无禁")
            if path in ("/guide/", "/rules/"):
                self.assertNotContains(page, "START 15")
        studio = self.client.get("/studio/?project=second")
        self.assertContains(studio, 'type="hidden" name="project" value="second"')
        self.assertContains(studio, f"/download/{other.active_id}/")
        self.assertNotContains(studio, f"/download/{first.active_id}/")
        self.assertContains(self.client.get("/profile/"), "测试项目")
        self.sign_in("competitor", 2)
        self.activate("Opponent")
        match = claim(1)
        self.assertEqual(match.first.engine.project, GOMOKU)
        self.assertEqual(match.second.engine.project, GOMOKU)
        for black in (match.first_id, match.second_id):
            self.assertEqual(
                settle(match.pk, str(match.lease), {"game": sample_game(match.opening.moves), "black": black}), 200
            )
            if black == match.first_id:
                match = claim(1)
        other_ladder = self.client.get("/?project=second")
        self.assertNotContains(other_ladder, "Opponent")
        self.assertNotContains(other_ladder, 'id="broadcast"')
        self.assertNotContains(other_ladder, "broadcast.js")
        self.assertContains(other_ladder, "/studio/?project=second")
        self.assertNotContains(self.client.get("/games/?project=second"), "Opponent")
        self.assertContains(self.client.get("/games/"), "Opponent")

    def test_account_pages_show_one_engine_and_no_target_selector(self):
        self.activate("Example")
        for lang in ("zh", "en"):
            self.client.cookies["lang"] = lang
            for path in ("/guide/", "/studio/", "/profile/"):
                page = self.client.get(path)
                self.assertNotRegex(
                    page.content.decode(), r"(?i)团队|成员|个人引擎|\bteam\b|members|personal engine"
                )
                self.assertNotContains(page, 'name="target"')
                self.assertNotContains(page, '<select name="engine"')
                if path != "/profile/":
                    self.assertContains(page, "每小时最多提交 10 次" if lang == "zh" else "10 times per hour")
                if path != "/guide/":
                    self.assertContains(page, "Example")

    @patch.dict(PROJECTS, {"second": Project("second", "测试项目", "Test competition")})
    def test_rolling_limit_is_per_account_and_competition(self):
        engine = self.activate("One")
        for _ in range(9):
            self.assertEqual(self.submit().status_code, 201)
            job = claim(0)
            self.assertEqual(settle(job.pk, str(job.lease), {"status": "archive"}), 200)
        end = engine.active.created + timedelta(hours=1)
        with patch("django.utils.timezone.now", return_value=end - timedelta(milliseconds=250)):
            blocked = self.submit(engine=engine.pk)
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(blocked["Retry-After"], "1")
            self.assertEqual(self.client.get("/studio/").context["available_at"], end)
        self.assertEqual(Job.objects.count(), 10)
        self.assertEqual(self.submit(project="second").status_code, 201)
        self.sign_in("other", 2)
        self.assertEqual(self.submit().status_code, 201)
        self.client.force_login(self.owner)
        with patch("django.utils.timezone.now", return_value=end):
            self.assertEqual(self.submit().status_code, 201)
            self.assertEqual(self.submit().status_code, 409)

    def test_official_is_separate_from_players(self):
        with TemporaryDirectory() as folder:
            package = Path(folder) / "bot.tar.gz"
            package.write_bytes(b"example")
            call_command("submit_official", "cresto-hard", str(package), stdout=io.StringIO())
        engine = Engine.objects.get()
        self.assertIsNone(engine.owner_id)
        self.assertIsNone(engine.versions.get().submitted_by_id)
        job = claim(0)
        self.assertEqual(settle(job.pk, str(job.lease), validation(job)), 200)
        ladder = self.client.get("/")
        self.assertContains(ladder, "官方")
        self.assertNotContains(ladder, "data-relative")
        self.assertNotContains(ladder, "天梯排名")
        self.assertEqual(ladder.context["broadcast"]["games"], [])
        self.assertContains(self.client.get(f"/engine/{engine.pk}/", follow=True), "官方")
        self.assertEqual(self.submit(engine=engine.pk).status_code, 404)
        self.assertEqual(self.submit(name="Mine", is_official="1").status_code, 201)
        self.assertEqual(Engine.objects.get(owner=self.owner).name, "author")

    def test_official_replacement_preserves_stats_and_package_on_failure(self):
        def submit_official(content, status):
            with TemporaryDirectory() as folder:
                package = Path(folder) / "engine.tar.gz"
                package.write_bytes(content)
                call_command("submit_official", "cresto-medium", str(package), stdout=io.StringIO())
            job = claim(0)
            with patch("arena.similarity.enqueue") as compare, self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(settle(job.pk, str(job.lease), validation(job, status)), 200)
            self.assertEqual(compare.called, status == "passed")
            return Engine.objects.get(name="cresto-medium").active

        old = submit_official(b"first", "passed")
        self.assertIsNone(old.label)
        old.wins = 12
        old.save(update_fields=["wins"])
        failed = submit_official(b"invalid", "archive")
        self.assertEqual(failed.package.name, old.package.name)
        self.assertTrue(Path(old.package.path).exists())
        current = submit_official(b"second", "passed")
        self.assertNotEqual(current.pk, old.pk)
        self.assertIsNone(current.label)
        self.assertEqual(current.wins, 0)
        old.refresh_from_db()
        self.assertEqual(old.wins, 12)
        self.assertEqual(current.engine.wins, 0)
        self.assertNotEqual(current.created, old.created)
        self.assertEqual(Path(current.package.path).read_bytes(), b"second")
        self.assertEqual(Path(old.package.path).read_bytes(), b"first")
        self.assertEqual(current.engine.versions.filter(status="passed").count(), 2)
        self.assertNotContains(self.client.get("/"), "None")
        page = self.client.get(f"/engine/{current.engine_id}/", follow=True)
        self.assertNotContains(page, "data-release")
        self.assertNotContains(page, f"#{old.pk}")
        self.assertNotContains(page, 'class="version-picker"')

    def test_failed_update_keeps_previous_version(self):
        engine = self.activate("One")
        self.assertEqual(self.submit(engine=engine.pk).status_code, 201)
        job = claim(0)
        self.assertEqual(settle(job.pk, str(job.lease), {"status": "entry"}), 200)
        engine.refresh_from_db()
        self.assertEqual(engine.active.label, "v1")
        self.assertIsNone(Version.objects.get(status="entry").label)
        self.assertEqual(self.submit(engine=engine.pk, version="v99").status_code, 201)
        retry = claim(0)
        self.assertIsNone(retry.first.label)
        self.assertEqual(settle(retry.pk, str(retry.lease), validation(retry)), 200)
        engine.refresh_from_db()
        self.assertEqual(engine.active.label, "v2")
        self.assertEqual(settle(retry.pk, str(retry.lease), validation(retry)), 409)

    def test_first_pass_is_v1_after_failed_attempts(self):
        self.assertNotContains(self.client.get("/studio/"), 'name="version"')
        self.submit()
        engine = Engine.objects.get()
        for status in ("archive", "entry"):
            job = claim(0)
            settle(job.pk, str(job.lease), {"status": status})
            self.assertEqual(self.submit(engine=engine.pk).status_code, 201)
        self.assertEqual(Version.objects.filter(label=None).count(), 3)
        job = claim(0)
        settle(job.pk, str(job.lease), validation(job))
        engine.refresh_from_db()
        self.assertEqual(engine.active.label, "v1")
        self.assertEqual(Version.objects.filter(label=None).count(), 2)

    def test_games_search_both_colors_and_pagination(self):
        a = self.activate("Alpine")
        self.sign_in("bravo", 2)
        b = self.activate("Bravo")
        self.sign_in("charlie", 3)
        c = self.activate("Charlie")
        for first, second in [(a, b)] * 16 + [(b, c)]:
            moves = [[0, 0], [1, 0], [Job.objects.count() % 12, 1 + Job.objects.count() // 12]]
            opening = Opening.objects.create(
                pk=opening_id(GOMOKU, moves), moves=moves, project=GOMOKU, black_score=0.5
            )
            job = Job.objects.create(
                first=first.active, second=second.active, opening=opening, finished=timezone.now()
            )
            for black, white in [(first, second), (second, first)]:
                Game.objects.create(
                    job=job,
                    black=black.active,
                    white=white.active,
                    result="draw",
                    reason="full",
                    black_ms=10,
                    white_ms=20,
                )
        ladder = self.client.get("/")
        self.assertContains(ladder, "天梯对局")
        self.assertEqual(ladder.context["broadcast"]["games"], [])
        results = self.client.get("/games/", {"project": GOMOKU, "q": "LPi"})
        self.assertEqual(results.context["games"].paginator.count, 32)
        # Charlie is nearby on the ladder, but has never played Alpine.
        self.assertEqual(results.context["opponents"][1]["engine"], c)
        self.assertEqual(results.context["opponents"][1]["record"].games, 0)
        for game in results.context["games"]:
            self.assertEqual({game.black_id, game.white_id}, {a.active_id, b.active_id})
        self.assertContains(results, f"page=2&amp;engine={a.pk}&amp;version={a.active_id}#history")
        page = self.client.get("/games/", {"page": 2, "q": " LPi "})
        self.assertEqual(len(page.context["games"]), 2)
        self.assertContains(self.client.get("/games/?q=missing"), "没有找到匹配的对局")

    def test_three_match_slots_refill_and_recover_independently(self):
        self.activate("One")
        self.sign_in("second", 2)
        self.activate("Two")
        jobs = [claim(slot) for slot in (1, 2, 3)]
        self.assertEqual(len({job.pk for job in jobs}), 3)
        self.assertEqual(len({job.opening_id for job in jobs}), 3)
        self.assertIsNone(claim(2))
        self.assertIsNone(claim(0))
        old = jobs[1]
        resumed = claim(2, resume=True)
        self.assertEqual(resumed.pk, old.pk)
        self.assertEqual(settle(old.pk, str(old.lease), {}), 409)
        with self.settings(WORKER_TOKEN="test"):
            black = resumed.first_id
            for _ in range(10):
                result = self.client.post(
                    f"/queue/{resumed.pk}/result/",
                    {"game": sample_game(resumed.opening.moves), "black": black, "refill": True},
                    content_type="application/json",
                    HTTP_AUTHORIZATION="Bearer test",
                    HTTP_X_LEASE=str(resumed.lease),
                )
                self.assertEqual(result.status_code, 200)
                black = result.json()["black"]
                resumed = Job.objects.get(pk=result.json()["id"], slot=2, finished=None)
        self.assertEqual(Job.objects.filter(finished=None).count(), 3)
        self.assertEqual(Game.objects.count(), 10)
        self.sign_in("third", 3)
        self.assertEqual(self.submit().status_code, 201)
        self.assertIsNone(claim(0).second_id)

    def test_color_swap_and_single_settlement(self):
        a = self.activate("One")
        self.sign_in("second", 2)
        b = self.activate("Two")
        job = claim(1)
        stale = str(job.lease)
        job.expires = timezone.now()
        job.save(update_fields=["expires"])
        self.assertEqual(claim(1).pk, job.pk)
        job.refresh_from_db()
        lease = str(job.lease)
        win = sample_game(job.opening.moves, "black")
        draw = sample_game(job.opening.moves)
        self.assertEqual(settle(job.pk, lease, {"games": [win]}), 400)
        self.assertEqual(Game.objects.count(), 0)
        first = {"game": win, "black": a.active_id}
        self.assertEqual(settle(job.pk, stale, first), 409)
        self.assertEqual(settle(job.pk, lease, first), 200)
        self.assertEqual(settle(job.pk, lease, first), 409)
        self.assertEqual(Game.objects.count(), 1)
        self.assertEqual(self.client.get("/games/").context["games"].paginator.count, 0)
        self.assertNotContains(self.client.get("/games/?q=One"), "黑胜")
        second = claim(1)
        self.assertEqual(second.pk, job.pk)
        self.assertEqual(settle(job.pk, str(second.lease), first), 409)
        result = {"game": draw, "black": b.active_id}
        self.assertEqual(settle(job.pk, str(second.lease), result), 200)
        self.assertEqual(settle(job.pk, str(second.lease), result), 409)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertAlmostEqual(a.rating - b.rating, 139.629598, places=5)
        self.assertAlmostEqual(a.rating + b.rating, 3000)
        self.assertEqual(a.active.rate, "75.0%")
        self.assertEqual(b.rate, "25.0%")
        self.assertEqual(
            list(Game.objects.order_by("id").values_list("black_id", flat=True)), [a.active_id, b.active_id]
        )
