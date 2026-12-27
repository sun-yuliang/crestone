from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from .models import GitHubAccount
from .projects import GOMOKU


@override_settings(GITHUB_CLIENT_ID="test", GITHUB_CLIENT_SECRET="test")
class GitHubTests(TestCase):
    def begin(self, target="/studio/"):
        response = self.client.post("/login/github/", {"next": target})
        query = parse_qs(urlsplit(response.url).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertNotIn("scope", query)
        return {"state": query["state"][0], "code": "test"}

    @patch("arena.github.github_json")
    def test_sign_in_tracks_id_not_handle(self, remote):
        legacy = User.objects.create_user("player")
        remote.side_effect = [
            {"access_token": "test"},
            {"id": 17, "login": "player"},
            {"access_token": "test"},
            {"id": 17, "login": "renamed"},
        ]
        result = self.client.get("/login/github/callback/", self.begin("/profile/"))
        self.assertRedirects(result, "/profile/")
        account = GitHubAccount.objects.get(pk=17)
        self.assertNotEqual(account.user, legacy)
        self.assertFalse(account.user.has_usable_password())
        self.assertNotIn("github_flow", self.client.session)
        self.client.post("/logout/")
        result = self.client.get("/login/github/callback/", self.begin("//example.invalid"))
        self.assertRedirects(result, "/studio/")
        self.assertEqual(GitHubAccount.objects.get(pk=17).login, "renamed")
        self.assertEqual(self.client.session["_auth_user_id"], str(account.user_id))

    @patch("arena.github.github_json")
    def test_github_returns_to_device_approval_without_granting_access(self, remote):
        agent = self.client_class()
        start = agent.post("/api/v2/devices/", {"project": GOMOKU, "platform": "Linux"}).json()
        url = urlsplit(start["verification_url"]).path
        headers = {"HTTP_AUTHORIZATION": "Device " + start["credential"]}
        self.assertRedirects(self.client.get(url), f"/login/?next={url}")
        remote.side_effect = [{"access_token": "test"}, {"id": 77234, "login": "tester"}]
        self.assertRedirects(self.client.get("/login/github/callback/", self.begin(url)), url)
        self.assertContains(self.client.get(url), "允许此设备自动提交")
        self.assertEqual(agent.get("/api/v2/submissions/", **headers).status_code, 202)
        user = User.objects.get()
        self.assertEqual(
            self.client.post(url, {"decision": "approve", "owner": user.pk, "target": "tester"}).status_code, 302
        )
        self.assertTrue(agent.get("/api/v2/submissions/", **headers).json()["can_submit"])

    @patch("arena.github.github_json")
    def test_invalid_or_reused_callback_never_signs_in(self, remote):
        flow = self.begin()
        path = "/login/github/callback/"
        self.client.get(path, {**flow, "state": "wrong"})
        self.client.get(path, flow)
        denied = self.client.get(path, {"state": self.begin()["state"], "error": "access_denied"})
        self.assertRedirects(denied, "/login/?next=%2Fstudio%2F")
        remote.assert_not_called()
        self.assertFalse(User.objects.exists())
        self.assertNotContains(self.client.get("/login/"), 'type="password"')
        self.assertRedirects(self.client.get("/register/"), "/login/")
