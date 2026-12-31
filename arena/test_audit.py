from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .audit import HOUR, build_report, hour_of, live_counts, record
from .github import account_for
from .models import AuditHour, AuditMember, Engine, ForumPost, PlayGame, PlayHost, SubmissionDevice, Version
from .projects import GOMOKU
from .test_play import available, send


@override_settings(ADMIN_GITHUB_ID="937")
class AuditTests(TestCase):
    url = "/admin/audit/"

    def setUp(self):
        self.admin = account_for(937, "moderator")
        self.member = account_for(638, "player")
        self.now = timezone.now()
        self.hour = hour_of(self.now)

    def test_dashboard_and_live_counts_are_private(self):
        for user in (None, User.objects.create_superuser("staff"), self.member):
            if user:
                self.client.force_login(user)
            for path in (self.url, self.url + "?live=1"):
                self.assertEqual(self.client.get(path).status_code, 403)
            self.assertNotContains(self.client.get("/"), self.url)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/admin/"), self.url)
        for days in (1, 3, 7, 30):
            response = self.client.get(self.url, {"days": days})
            self.assertContains(response, 'id="audit-data"')
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(len(response.context["charts"]["hours"]), 24 * days)
            self.assertEqual(len(response.context["charts"]["averages"]), 24)
        self.assertEqual(self.client.get(self.url + "?days=90").status_code, 404)
        self.assertEqual(self.client.get(self.url + "?project=other").status_code, 404)
        live = self.client.get(self.url + "?live=1")
        self.assertEqual(set(live.json()), {"online", "playing", "queue", "waiting"})
        self.assertIn("no-store", live["Cache-Control"])

    def test_presence_is_deduplicated_across_tabs_and_hour_boundary(self):
        self.assertEqual(self.client.post("/presence/").status_code, 403)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get("/presence/").status_code, 405)
        secure = Client(enforce_csrf_checks=True)
        secure.force_login(self.member)
        self.assertEqual(secure.post("/presence/").status_code, 403)
        for _ in range(3):
            self.assertEqual(self.client.post("/presence/", {"user": self.admin.pk}).status_code, 204)
        self.assertEqual(AuditMember.objects.get().user_id, self.member.pk)
        before = self.hour + timedelta(minutes=59)
        record(self.member.pk, GOMOKU, before)
        record(self.member.pk, GOMOKU, before + timedelta(minutes=2))
        self.assertEqual(live_counts(GOMOKU, before + timedelta(minutes=3))["online"], 1)
        self.assertEqual(live_counts(GOMOKU, before + timedelta(minutes=8))["online"], 0)

    def test_only_accepted_actions_count_and_history_survives_expiry(self):
        self.enterContext(patch("arena.similarity.enqueue"))
        version = available()
        self.client.force_login(self.member)
        second = Client()
        second.force_login(self.admin)

        def start(client, **kw):
            return send(client, "start", engine=version.engine_id, human=0, **kw)

        self.assertEqual(start(self.client).status_code, 503)
        self.assertFalse(AuditMember.objects.exists())
        PlayHost.objects.update(heartbeat=timezone.now(), worker=uuid4())
        game = start(self.client).json()
        self.assertEqual(start(self.client).status_code, 409)
        self.assertEqual(send(self.client, "resume").status_code, 200)
        self.assertEqual(send(self.client, "state", id=game["id"]).status_code, 200)
        self.assertEqual(send(self.client, "move", id=game["id"], ply=0, point=[42, 0]).status_code, 400)
        self.assertEqual(send(self.client, "move", id=game["id"], ply=0, point=[7, 7]).status_code, 200)
        self.assertEqual(start(self.client, id=game["id"]).status_code, 200)
        other = start(second).json()
        self.assertEqual(live_counts(GOMOKU, timezone.now())["playing"], 2)
        send(second, "state", id=other["id"], hidden=True)
        self.assertEqual(live_counts(GOMOKU, timezone.now())["playing"], 1)
        PlayGame.objects.all().delete()
        report = build_report(GOMOKU, 1, timezone.now())
        self.assertEqual(report["playing"], 0)
        self.assertEqual(report["totals"]["starts"], 3)
        self.assertEqual(report["totals"]["moves"], 1)
        self.assertEqual(report["totals"]["players"], 2)
        self.assertEqual(report["totals"]["peak"], 2)

    def test_unknown_history_and_complete_means_including_zero_hours(self):
        AuditHour.objects.all().delete()
        first = self.hour - HOUR * 27 + timedelta(minutes=10)
        record(self.member.pk, GOMOKU, first, "start")
        record(self.member.pk, GOMOKU, self.hour - HOUR * 25, "start")
        record(self.member.pk, GOMOKU, self.hour - HOUR, "start")
        record(self.admin.pk, GOMOKU, self.hour - HOUR, "start")
        record(self.admin.pk, GOMOKU, self.now, "start")
        report = build_report(GOMOKU, 7, self.now)
        hours = report["charts"]["hours"]
        self.assertIsNone(hours[-29]["players"])
        self.assertEqual(hours[-28]["players"], 1)
        self.assertEqual(hours[-27]["players"], 0)
        self.assertEqual(report["totals"]["players"], 2)
        self.assertEqual(report["totals"]["starts"], 5)
        self.assertEqual(report["avg"]["players"], "0.12")
        self.assertEqual(report["charts"]["averages"][hours[-2]["hour"]]["players"], 1.5)
        self.assertEqual(build_report(GOMOKU, 1, self.now)["totals"]["starts"], 3)

    def test_submission_time_channels_outcomes_and_official_exclusion(self):
        engine = Engine.objects.create(name="E", owner=self.member)
        device = SubmissionDevice.objects.create(user=self.member, project=GOMOKU)
        for status in ("passed", "crash", "pending"):
            v = Version.objects.create(
                engine=engine,
                submitted_by=self.member.github,
                status=status,
                device=device if status == "passed" else None,
            )
            Version.objects.filter(pk=v.pk).update(created=self.hour - HOUR)
        Version.objects.create(engine=Engine.objects.create(name="official"), status="passed")
        Version.objects.create(
            engine=Engine.objects.create(name="other", project="other"), submitted_by=self.member.github
        )
        topic = ForumPost.objects.create(author=self.member, category="games", title="Test", body="ok")
        ForumPost.objects.create(author=self.admin, thread=topic, body="reply")
        report = build_report(GOMOKU, 3, timezone.now())
        self.assertEqual(report["queue"], 1)
        for metric, value in {
            "submissions": 3,
            "authors": 1,
            "agent": 1,
            "web": 2,
            "passed": 1,
            "failed": 1,
            "pending": 1,
        }.items():
            self.assertEqual(report["totals"][metric], value)
            self.assertEqual(report["charts"]["hours"][-2][metric], value)
        self.assertEqual(report["totals"]["rate"], "50.0%")
        self.assertEqual(report["totals"]["topics"], 1)
        self.assertEqual(report["totals"]["replies"], 1)
