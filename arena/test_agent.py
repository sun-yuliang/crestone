import hashlib
import io
import os
import secrets
import tarfile
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, LiveServerTestCase, TestCase
from django.utils import timezone

from .agent import upload
from .github import account_for
from .ladder import claim, settle
from .models import Engine, Job, SubmissionDevice, Version
from .projects import GOMOKU
from .similarity import backfill, executor
from .static import submit as client_tool
from .testing import validation

API = "/api/v2/submissions/"
DEVICE = "/api/v2/devices/"
EMAIL = "alpha@example.org"


def package():
    return SimpleUploadedFile("engine.tar.gz", b"private")


def archive(data, timestamp):
    output = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=output) as tar:
        member = tarfile.TarInfo("pbrain")
        member.mtime = timestamp
        member.mode = 0o755
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return SimpleUploadedFile("test.tar.gz", output.getvalue())


class DeviceTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=Path(folder.name)))
        self.agent = Client(enforce_csrf_checks=True)
        self.user = account_for(71234, "author")
        self.user.email = EMAIL
        self.user.save(update_fields=["email"])
        self.client.force_login(self.user)

    def device(self, name="Laptop"):
        response = self.agent.post(DEVICE, {"project": GOMOKU, "platform": "Windows 11", "device_name": name})
        self.assertEqual(response.status_code, 201)
        self.assertIn("no-store", response["Cache-Control"])
        data = response.json()
        secret = data["credential"]
        url = urlsplit(data["verification_url"]).path
        self.assertNotIn(secret, url)
        device = SubmissionDevice.objects.get(digest=hashlib.sha256(secret.encode()).hexdigest())
        self.assertNotIn("code", data)
        self.assertEqual(url, f"/devices/{device.pk}/approve/")
        return url, {"HTTP_AUTHORIZATION": "Device " + secret}

    def approve(self, name="Laptop"):
        url, auth = self.device(name)
        self.assertEqual(
            self.client.post(url, {"decision": "approve", "target": "author", "owner": self.user.pk}).status_code,
            302,
        )
        return auth

    def upload(self, auth, **extra):
        return self.agent.post(API, {"project": GOMOKU, "package": package(), **extra}, **auth)

    def finish(self, status, **data):
        job = claim(0)
        self.assertEqual(settle(job.pk, str(job.lease), {**validation(job, status), **data}), 200)

    def test_device_possession_never_approves_in_browser(self):
        url, auth = self.device()
        self.assertEqual(self.agent.get(url).status_code, 302)
        self.assertEqual(self.client.get(API).status_code, 401)
        pending = self.agent.get(API, **auth)
        self.assertEqual(pending.status_code, 202)
        self.assertEqual(set(pending.json()), {"authorized", "verification_url"})
        self.assertEqual(self.upload(auth).status_code, 403)
        self.agent.force_login(self.user)
        for lang, button in (("zh", "允许此设备自动提交"), ("en", "Allow automatic submissions")):
            self.agent.cookies["lang"] = lang
            page = self.agent.get(url)
            self.assertContains(page, "Laptop · Windows 11")
            self.assertContains(page, button)
            self.assertNotContains(page, 'name="name"')
            self.assertNotContains(page, "<code>")
        self.assertEqual(self.upload(auth).status_code, 403)
        decision = {"decision": "approve", "target": "author", "owner": self.user.pk}
        self.assertEqual(self.agent.post(url, decision).status_code, 403)
        csrf = self.agent.cookies["csrftoken"].value
        self.assertEqual(self.agent.post(url, decision, HTTP_X_CSRFTOKEN=csrf).status_code, 302)
        self.assertEqual(self.client.post(url, decision).status_code, 404)
        self.assertNotContains(self.client.get("/profile/"), auth["HTTP_AUTHORIZATION"][7:])
        self.assertEqual(self.client.post("/profile/tokens/", {}).status_code, 404)

    def test_device_display_name_is_optional_and_not_a_form_field(self):
        for name in ("", "a" * 27, "<script>", "example.local", "test\nname"):
            url, _ = self.device(name)
            self.assertContains(self.client.get(url), '<h1 dir="auto">Windows 11</h1>')
        url, _ = self.device("书房电脑")
        self.assertContains(self.client.get(url), "书房电脑 · Windows 11")
        self.client.post(url, {"decision": "approve", "owner": self.user.pk, "target": "author", "name": "Changed"})
        self.assertEqual(SubmissionDevice.objects.get(user=self.user).name, "书房电脑 · Windows 11")

    def test_repair_and_repeated_releases_are_private_to_each_device(self):
        auth = self.approve()
        other = self.approve("Desktop")
        self.assertTrue(self.client.get("/studio/?access=result").context["waiting_agent"])
        self.assertEqual(self.upload(auth, project="other").status_code, 400)
        self.assertEqual(self.upload(auth, id=1).status_code, 400)
        self.assertEqual(self.upload(auth, package=SimpleUploadedFile("bad.zip", b"a")).status_code, 400)
        first = self.upload(auth)
        self.assertEqual(first.status_code, 201)
        with patch("arena.submissions.upload_digest") as digest:
            self.assertEqual(self.upload(auth).status_code, 409)
            digest.assert_not_called()
        self.assertEqual(self.agent.get(first["Location"], **other).status_code, 404)
        self.assertNotIn("latest", self.agent.get(API, **other).json())
        self.assertEqual(self.agent.get("/download/1/", **auth).status_code, 302)
        self.assertEqual(self.agent.post("/queue/claim/", **auth).status_code, 403)
        self.finish("protocol", stage="BOARD")
        result = self.agent.get(first["Location"], **auth).json()
        self.assertEqual(result["stage"], "BOARD")
        self.assertIn("x,y", result["message"])
        for n, device in enumerate((auth, other, auth, other), 1):
            submission = self.upload(device)
            self.assertEqual(submission.status_code, 201)
            self.finish("passed")
            current = self.agent.get(API, **device)
            self.assertNotContains(current, EMAIL)
            self.assertTrue(current.json()["can_submit"])
            report = self.agent.get(submission["Location"], **device).json()
            self.assertEqual((report["version"], report["active"]), (f"v{n}", True))
        studio = self.client.get("/studio/?access=result")
        self.assertFalse(studio.context["waiting_agent"])
        self.assertNotContains(studio, "history=1")
        self.assertNotContains(studio, "查看当前版查重")
        self.assertContains(studio, 'class="card submission"', count=5)
        self.assertContains(studio, 'href="/similarity/', count=1)
        for url in ("/", f"/author/{self.user.pk}/", f"/engine/{report['engine_id']}/", "/similarity/"):
            public = self.agent.get(url, follow=True)
            for private in (EMAIL, "Laptop", "Desktop"):
                self.assertNotContains(public, private)
        for name in ("Laptop", "Desktop"):
            self.assertContains(self.client.get("/profile/"), name)
            self.assertContains(self.client.get("/studio/"), name)
        self.assertFalse(SubmissionDevice.objects.filter(last_used_at=None).exists())

    def test_only_pending_pairings_expire(self):
        auth = self.approve()
        url, waiting = self.device()
        past = timezone.now() - timedelta(days=365)
        SubmissionDevice.objects.update(created=past)
        SubmissionDevice.objects.filter(user=self.user).update(approved_at=past)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.agent.get(API, **waiting).status_code, 401)
        self.client.post("/logout/")
        for _ in range(4):
            self.assertEqual(self.upload(auth).status_code, 201)
            self.finish("entry")
        self.assertTrue(self.agent.get(API, **auth).json()["can_submit"])

    def test_old_permissions_are_gone_and_pairing_is_account_bound(self):
        url, auth = self.device()
        for old in (
            "/api/v1/authorize/",
            "/api/v1/submissions/",
            "/api/v1/submissions/1/",
            f"/agent/{SubmissionDevice.objects.get().pk}/",
            "/profile/tokens/",
        ):
            self.assertEqual(self.client.post(old, {}).status_code, 404)
        self.assertEqual(
            self.agent.get(
                API, HTTP_AUTHORIZATION=auth["HTTP_AUTHORIZATION"].replace("Device ", "Bearer ")
            ).status_code,
            401,
        )
        decision = {"decision": "approve", "owner": self.user.pk, "target": "author"}
        self.assertEqual(self.client.post(url, {**decision, "owner": self.user.pk + 1}).status_code, 409)
        self.assertEqual(self.client.post(url, {**decision, "target": "wrong"}).status_code, 409)
        self.assertEqual(self.upload(auth).status_code, 403)
        self.assertEqual(self.client.post(url, decision).status_code, 302)
        self.assertEqual(self.client.get(API).status_code, 401)
        self.assertEqual(self.agent.get("/profile/", **auth).status_code, 302)
        self.assertEqual(self.agent.post(DEVICE, {"project": "other"}).status_code, 400)

    def test_web_uploads_and_renames_do_not_invalidate_a_device(self):
        auth = self.approve()
        self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 201)
        self.finish("passed")
        self.assertEqual(self.client.post("/profile/", {"engine_name": "New Name"}).status_code, 302)
        self.assertEqual(self.agent.get(API, **auth).json()["engine"], "New Name")
        self.assertEqual(self.upload(auth).status_code, 201)
        self.finish("passed")
        self.assertEqual(Engine.objects.get().active.label, "v2")

    def test_web_shares_limit_and_pending_state(self):
        auth = self.approve()
        self.assertEqual(self.upload(auth).status_code, 201)
        self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 409)
        self.finish("illegal")
        for _ in range(9):
            self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 201)
            self.finish("timeout")
        response = self.upload(auth)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertFalse(self.agent.get(API, **auth).json()["can_submit"])

    def test_rollback_removes_new_package_and_preserves_existing_files(self):
        auth = self.approve()
        self.upload(auth)
        self.finish("entry")
        original = Path(Version.objects.get().package.path)
        with patch("arena.submissions.Job.objects.create", side_effect=OSError), self.assertRaises(OSError):
            self.upload(auth)
        self.assertEqual(list(original.parent.iterdir()), [original])
        self.assertEqual(Version.objects.count(), 1)

    def test_revocation_while_receiving_package_blocks_enqueue(self):
        self.approve()
        device = SubmissionDevice.objects.get()
        self.client.post(f"/devices/{device.pk}/revoke/")
        # The upload began with an authorized snapshot and finished after revocation.
        self.assertEqual(upload(device, package()).status_code, 401)
        self.assertFalse(Version.objects.exists())
        device.refresh_from_db()
        self.assertIsNone(device.last_used_at)

    def test_revocation_stops_pending_publication(self):
        auth = self.approve()
        self.assertEqual(self.upload(auth).status_code, 201)
        device = SubmissionDevice.objects.get()
        other = self.approve("Desktop")
        url = f"/devices/{device.pk}/revoke/"
        self.client.force_login(User.objects.create_user("other"))
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.finish("passed")
        self.assertEqual(Version.objects.get().status, "revoked")
        self.assertIsNone(Engine.objects.get().active_id)
        self.assertEqual(self.agent.get(API, **auth).status_code, 401)

        self.assertTrue(self.agent.get(API, **other).json()["can_submit"])
        self.assertContains(self.client.get("/profile/"), "Desktop")
        self.assertNotContains(self.client.get("/profile/"), "Laptop")
        self.assertEqual(self.upload(other).status_code, 201)
        self.finish("passed")
        self.assertIsNotNone(Engine.objects.get().active_id)

    def test_github_rename_preserves_approved_device_and_submitter(self):
        auth = self.approve()
        account_for(71234, "renamed")
        self.assertEqual(self.agent.get(API, **auth).json()["engine"], "renamed")
        self.assertEqual(self.upload(auth).status_code, 201)
        self.finish("passed")
        version = Version.objects.get()
        self.assertEqual(version.submitted_by_id, 71234)
        self.assertEqual(version.engine.owner_id, self.user.pk)
        self.assertEqual(version.device.user_id, self.user.pk)
        self.assertContains(self.client.get("/profile/"), "@renamed")
        self.assertEqual(self.client.get("/password/").status_code, 404)
        self.assertEqual(self.client.get("/forgot/").status_code, 404)

    def test_disabled_owner_cannot_publish_in_flight_web_build(self):
        self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 201)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.finish("passed")
        self.assertEqual(Version.objects.get().status, "revoked")
        self.assertIsNone(Engine.objects.get().active_id)

    def test_streaming_upload_size_limit(self):
        auth = self.approve()
        with patch("arena.upload.MAX_UPLOAD", 2):
            self.assertEqual(self.upload(auth).status_code, 400)
            self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 400)
        self.assertFalse(Version.objects.exists())

    def test_denial_and_disabled_account(self):
        url, auth = self.device()
        self.assertEqual(self.client.post(url, {"decision": "deny"}).status_code, 302)
        self.assertEqual(self.agent.get(API, **auth).status_code, 401)
        auth = self.approve()
        User.objects.update(is_active=False)
        self.assertEqual(self.upload(auth).status_code, 401)

    def test_web_and_device_reject_repacked_earlier_release_before_enqueue(self):
        auth = self.approve()

        for data in (b"first", b"updated"):
            self.assertEqual(self.upload(auth, package=archive(data, 1)).status_code, 201)
            digest = hashlib.sha256(hashlib.sha256(data).digest()).hexdigest()
            self.finish("passed", fingerprint=digest)
        original = Engine.objects.get().active_id
        web = self.client.post("/submit/", {"package": archive(b"first", 2)})
        self.assertEqual(web.status_code, 409)
        self.assertIn("完全相同", web.json()["error"])
        for data in (b"first", b"updated"):
            api = self.upload(auth, package=archive(data, 3))
            self.assertEqual(api.status_code, 409)
            self.assertIn("Identical", api.json()["message"])
        self.assertEqual(Version.objects.count(), 2)
        self.assertEqual(Job.objects.count(), 2)
        self.assertEqual(Engine.objects.get().active_id, original)
        self.assertEqual(self.upload(auth, package=archive(b"changed", 3)).status_code, 201)

    def test_duplicate_rejected_similar_allowed_and_privately_flagged(self):
        auth = self.approve()
        program = b"#!/usr/bin/python3\n" + b"".join(f"item_{n} = {n}\n".encode() for n in range(128))
        self.assertEqual(self.upload(auth, package=archive(program, 1)).status_code, 201)
        self.finish("passed", fingerprint="a" * 64)
        active = Engine.objects.get().active_id
        self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 201)
        self.finish("passed", fingerprint="a" * 64)
        self.assertEqual(Version.objects.first().status, "duplicate")
        self.assertEqual(Engine.objects.get().active_id, active)
        self.client.force_login(account_for(71924, "rival"))
        self.assertEqual(self.client.post("/submit/", {"package": package()}).status_code, 201)
        self.finish("passed", fingerprint="a" * 64)
        self.assertEqual(Version.objects.first().status, "duplicate")
        updated = archive(program + b"# new wrapper\n", 2)
        self.assertEqual(self.client.post("/submit/", {"package": updated}).status_code, 201)
        self.finish("passed", fingerprint="b" * 64)
        version = Version.objects.first()
        self.assertFalse(version.similarity_ready)
        studio = self.client.get("/studio/")
        self.assertNotContains(studio, "正在查重")
        self.assertNotContains(studio, 'data-pending id="reports"')
        backfill(GOMOKU)
        version.refresh_from_db()
        self.assertTrue(version.similar)
        self.assertTrue(version.similarity_ready)
        self.assertEqual(version.label, "v1")
        studio = self.client.get("/studio/")
        self.assertContains(studio, "天梯显示名称")
        self.assertContains(studio, "核心代码、算法和模型权重", count=1)
        self.assertNotContains(studio, "相似度过高")
        self.assertNotContains(studio, "MESSAGE WINRATE")
        self.assertNotContains(studio, "INFO max_memory")
        self.assertNotContains(studio, "查看查重结果")
        self.assertNotContains(self.agent.get("/"), "程序片段")
        self.assertNotContains(self.agent.get(f"/engine/{version.engine_id}/", follow=True), "程序片段")


class ClientFlowTests(LiveServerTestCase):
    host = "127.0.0.1"

    def test_bounded_multipart_and_changed_file(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "test.tar.gz"
        content = b"a" * (700 << 10)
        path.write_bytes(content)
        with path.open("rb") as source:
            parts = list(client_tool.multipart(source, os.fstat(source.fileno()), b"start", b"end"))
        self.assertLessEqual(max(map(len, parts)), 256 << 10)
        self.assertEqual(b"".join(parts), b"start" + content + b"end")
        with path.open("r+b") as source:
            body = client_tool.multipart(source, os.fstat(source.fileno()), b"start", b"end")
            self.assertEqual(next(body), b"start")
            source.truncate(1)
            with self.assertRaises(OSError):
                list(body)

    def test_only_short_device_names_leave_the_client(self):
        with patch.object(client_tool.socket, "gethostname", return_value="My-PC.example.test"):
            self.assertEqual(client_tool.device_details()["device_name"], "My-PC")
        for value in ("127.0.0.1", "localhost", "x" * 27, "bad@host"):
            with patch.object(client_tool.socket, "gethostname", return_value=value):
                self.assertNotIn("device_name", client_tool.device_details())
        with patch.object(client_tool.socket, "gethostname", side_effect=OSError):
            self.assertEqual(set(client_tool.device_details()), {"project", "platform"})

    def test_client_reuses_pairing_across_retries_releases_and_device_revocation(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=root / "private"))
        owner = account_for(71923, "player")
        self.client.force_login(owner)
        pairings = []

        def run(folder, status, version=None):
            package = root / (folder + ".tar.gz")
            package.write_bytes(archive((version or status).encode(), 1).read())
            output = io.StringIO()

            def tick(_):
                last = output.getvalue().splitlines()[-1]
                if last.startswith("Pair on"):
                    page = urlsplit(last.split()[3]).path
                    self.assertEqual(len(last.split()), 4)
                    self.assertContains(self.client.get(page), folder)
                    pairings.append(folder)
                    self.client.post(page, {"decision": "approve", "target": owner.github.login, "owner": owner.pk})
                else:
                    job = claim(0)
                    self.assertIsNotNone(job)
                    self.assertEqual(settle(job.pk, str(job.lease), validation(job, status)), 200)
                    executor.submit(lambda: None).result(timeout=5)

            with (
                patch("sys.stdout", output),
                patch.object(client_tool, "time") as clock,
                patch.object(client_tool.socket, "gethostname", return_value=folder + ".example.test"),
                patch.object(client_tool, "device_directory", return_value=root / folder),
            ):
                clock.sleep.side_effect = tick
                if version:
                    result = client_tool.submit(self.live_server_url, package)
                    self.assertEqual(result["version"], version)
                    self.assertTrue(result["active"])
                else:
                    with self.assertRaisesRegex(SystemExit, "No release"):
                        client_tool.submit(self.live_server_url, package)
                    self.assertIn("Missing executable pbrain", output.getvalue())
                credential = client_tool.DeviceStore(self.live_server_url).load()
                self.assertTrue(credential and credential not in output.getvalue())
                self.assertTrue(
                    SubmissionDevice.objects.filter(
                        digest=hashlib.sha256(credential.encode()).hexdigest(),
                        name__startswith=folder,
                        revoked=False,
                    ).exists()
                )
                self.assertEqual(len(list((root / folder).glob("*.device"))), 1)

        run("laptop", "entry")
        run("laptop", "passed", "v1")
        run("laptop", "passed", "v2")
        run("desktop", "passed", "v3")
        self.assertEqual(pairings, ["laptop", "desktop"])
        device = SubmissionDevice.objects.get(name__startswith="laptop")
        self.client.post(f"/devices/{device.pk}/revoke/")
        run("desktop", "passed", "v4")
        run("laptop", "passed", "v5")
        self.assertEqual(pairings, ["laptop", "desktop", "laptop"])
        self.assertEqual(SubmissionDevice.objects.filter(revoked=False).count(), 2)

    def test_interrupted_first_run_resumes_the_same_pairing(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=root / "private"))
        self.enterContext(patch.object(client_tool, "device_directory", return_value=root / "credentials"))
        user = account_for(71923, "player")
        self.client.force_login(user)
        path = root / "engine.tar.gz"
        path.write_bytes(b"build")
        output = io.StringIO()
        with patch("sys.stdout", output), patch.object(client_tool, "time") as clock:
            clock.sleep.side_effect = InterruptedError
            for _ in range(2):
                with self.assertRaises(InterruptedError):
                    client_tool.submit(self.live_server_url, path)
            first, second = output.getvalue().splitlines()
            self.assertTrue(first == second and first.startswith("Pair on"))
            self.assertEqual(SubmissionDevice.objects.count(), 1)
            page = urlsplit(first.split()[3]).path
            self.client.post(page, {"decision": "approve", "target": user.github.login, "owner": user.pk})
            with self.assertRaises(InterruptedError):
                client_tool.submit(self.live_server_url, path)
            self.assertEqual(output.getvalue().count("Pair on"), 2)
            self.assertEqual(Version.objects.get().status, "pending")

    def test_store_is_private_scoped_and_does_not_leak_into_packages(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(client_tool, "device_directory", return_value=root / "devices"))
        record = client_tool.DeviceStore("https://example.org:443")
        with record.pairing_lock(), self.assertRaisesRegex(SystemExit, "Another client"), record.pairing_lock():
            self.fail("Concurrent pairing allowed")
        secret = secrets.token_urlsafe(32)
        record.save(secret)
        self.assertTrue(record.load() == secret)
        if os.name == "nt":
            self.assertTrue(secret.encode() not in record.path.read_bytes())
        else:
            self.assertEqual(record.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(record.path.parent.stat().st_mode & 0o777, 0o700)
            record.path.chmod(0o644)
            with self.assertRaises(SystemExit):
                record.load()
            record.path.chmod(0o600)
        other = client_tool.DeviceStore("https://example.org:8443")
        self.assertIsNone(other.load())
        other.path.write_bytes(record.path.read_bytes())
        other.path.chmod(0o600)
        with self.assertRaises(SystemExit):
            other.load()
        with patch.object(client_tool, "PROJECT", "other"):
            self.assertIsNone(client_tool.DeviceStore("https://example.org:443").load())
        (record.path.parent / "pbrain").write_bytes(b"demo")
        with self.assertRaisesRegex(SystemExit, "hidden"):
            client_tool.pack(record.path.parent, root / "engine.tar.gz")

    def test_cleartext_transport_refused_before_any_upload(self):
        for site in ("http://example.org", "https://user@example.org", "https://example.org/path"):
            with self.assertRaisesRegex(SystemExit, "HTTPS"):
                client_tool.submit(site, Path("empty"))
