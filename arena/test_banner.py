from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.utils.html import escape

from .github import account_for
from .models import SiteBanner
from .projects import GOMOKU


@override_settings(ADMIN_GITHUB_ID="937")
class BannerTests(TestCase):
    def setUp(self):
        self.admin = account_for(937, "moderator")
        self.client.force_login(self.admin)
        self.public = Client()
        self.url = f"/admin/?project={GOMOKU}"

    def post(self, action="publish", text="Tournament starts tomorrow", revision=0):
        return self.client.post(self.url, {"action": action, "text": text, "revision": revision})

    def test_only_configured_administrator_can_read_or_change_the_draft(self):
        SiteBanner.objects.create(text="Private draft")
        for user in (None, User.objects.create_superuser("moderator-staff"), account_for(31, "admin")):
            if user:
                self.public.force_login(user)
            self.assertNotContains(self.public.get("/"), "/admin/")
            self.assertNotContains(self.public.get(self.url), "Private draft", status_code=403)
            self.assertEqual(self.public.post(self.url, {"action": "publish", "revision": 0}).status_code, 403)
            self.assertEqual(self.public.get("/banner/").json(), {"text": ""})
        self.assertContains(self.client.get(self.url), "Private draft")
        with self.settings(ADMIN_GITHUB_ID=""):
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.post().status_code, 403)
        self.assertFalse(SiteBanner.objects.get().published)

    def test_publish_edit_and_withdraw_globally(self):
        self.assertFalse(SiteBanner.objects.exists())
        self.assertEqual(self.public.get("/banner/").json(), {"text": ""})
        self.assertFalse(SiteBanner.objects.exists())
        text = 'Notice <img src=x onerror="bad()"> & 消息'
        self.assertRedirects(self.post(text="  " + text + "  "), self.url + "&saved=publish")
        for url in ("/", "/games/?all=1", "/rules/", "/guide/", "/similarity/", "/login/"):
            page = self.public.get(url)
            self.assertContains(page, escape(text))
            self.assertNotContains(page, "<img src=x")
            self.assertLess(page.content.index(b'id="site-banner"'), page.content.index(b"<header>"))
        self.assertEqual(self.public.get("/banner/").json(), {"text": text})
        self.assertContains(self.client.get("/play/"), escape(text))
        self.assertEqual(self.post(text="Updated notice", revision=1).status_code, 302)
        self.assertNotContains(self.public.get("/"), escape(text))
        self.assertContains(self.public.get("/"), "Updated notice")
        self.assertRedirects(self.post("withdraw", text="Unsaved", revision=2), self.url + "&saved=withdraw")
        self.assertContains(self.client.get(self.url), "Updated notice")
        self.assertNotContains(self.public.get("/"), "Updated notice")
        self.assertNotContains(self.public.get("/rules/"), "Updated notice")
        state = self.public.get("/banner/")
        self.assertEqual(state.json(), {"text": ""})
        self.assertIn("no-store", state.headers["Cache-Control"])
        self.assertEqual(self.public.post("/banner/").status_code, 405)
        self.assertNotIn("Updated notice", self.client.get("/").content.decode())

    def test_ordered_notices_are_published_and_withdrawn_as_a_unit(self):
        lines = ["一" * 200, "二 <b>test</b>", "三", "四"]
        self.assertEqual(self.post(text=lines).status_code, 302)
        self.assertEqual(self.public.get("/banner/").json()["text"].splitlines(), lines)
        self.assertContains(self.public.get("/"), "<bdi data-banner-text>", count=4)
        self.assertNotContains(self.public.get("/"), "<b>test</b>")
        for invalid in (["first", ""], ["first", "a\nb"], ["x"] * 11, ["x", "y" * 201]):
            self.assertEqual(self.post(text=invalid, revision=1).status_code, 400)
        self.assertEqual(self.post(text=lines[::-1], revision=1).status_code, 302)
        self.assertEqual(self.post(text=["stale"], revision=1).status_code, 409)
        self.assertEqual(SiteBanner.visible_text().splitlines(), lines[::-1])
        self.assertEqual(self.post("withdraw", revision=2).status_code, 302)
        self.assertEqual(self.client.get(self.url).context["drafts"], lines[::-1])
        self.assertNotContains(self.public.get("/"), "二 &lt;b&gt;")
        self.assertEqual(self.public.get("/banner/").json(), {"text": ""})

    def test_reject_invalid_stale_or_unsafe_requests_without_overwriting(self):
        self.assertEqual(self.post(text="可" * 200).status_code, 302)
        for invalid in ("", "   ", "first\nsecond", "a\rb", "a\u2028b", "x\x00", "x" * 201):
            self.assertEqual(self.post(text=invalid, revision=1).status_code, 400)
        self.assertEqual(self.post("remove", revision=1).status_code, 400)
        self.assertEqual(self.post("withdraw", revision=0).status_code, 409)
        self.assertEqual(self.post(revision=0).status_code, 409)
        self.assertEqual(self.client.get(self.url + "&action=withdraw").status_code, 200)
        self.assertEqual(self.client.get("/admin/?project=unknown").status_code, 404)
        self.assertEqual(self.client.delete(self.url).status_code, 405)
        self.assertEqual(SiteBanner.visible_text(), "可" * 200)
        self.assertEqual(SiteBanner.objects.get().revision, 1)

    def test_csrf_required_on_both_actions(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.admin)
        browser.get(self.url)
        for i, action in enumerate(("publish", "withdraw")):
            data = {"action": action, "text": "Welcome", "revision": i}
            self.assertEqual(browser.post(self.url, data).status_code, 403)
            data["csrfmiddlewaretoken"] = browser.cookies["csrftoken"].value
            self.assertEqual(browser.post(self.url, data).status_code, 302)
