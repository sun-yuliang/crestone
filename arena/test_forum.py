from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from .forum import PAGE_SIZE
from .github import account_for
from .models import AccessWindow, ForumPost, ForumReaction


def signed_in(user):
    client = Client()
    client.force_login(user)
    return client


@override_settings(ADMIN_GITHUB_ID="937")
class ForumTests(TestCase):
    def setUp(self):
        self.admin = signed_in(account_for(937, "moderator"))
        self.owner = account_for(10, "first")
        self.author = signed_in(self.owner)
        self.other = signed_in(account_for(11, "second"))
        self.fields = {"title": "First question", "category": "games", "body": "Move 17?"}
        response = self.author.post("/forum/new/", self.fields)
        self.assertEqual(response.status_code, 302)
        self.thread = ForumPost.objects.get()
        self.url = f"/forum/{self.thread.pk}/"
        self.post = f"/forum/posts/{self.thread.pk}/"

    def order(self, path="/forum/"):
        return [t.title for t in self.client.get(path).context["pages"]]

    def test_public_read_and_authorization(self):
        self.assertContains(self.client.get(self.url), "Move 17?")
        self.assertNotContains(self.client.get("/forum/"), "/moderate/")
        for visitor in (self.client, signed_in(User.objects.create_superuser("staff"))):
            for url in ("/forum/new/", self.url, self.post + "react/", self.post + "edit/", self.post + "delete/"):
                self.assertEqual(visitor.post(url, self.fields).status_code, 403)
        for user in (self.client, self.other, self.author):
            for action in ("lock", "pin", "unpin", "unlock"):
                self.assertEqual(user.post(self.url + "moderate/", {"action": action}).status_code, 403)
        self.assertEqual(self.author.post("/forum/new/", {**self.fields, "pin": "on"}).status_code, 403)
        self.assertEqual(self.admin.get(self.url + "moderate/?action=pin").status_code, 405)
        self.assertEqual(self.admin.get(self.post + "react/").status_code, 405)
        self.assertEqual(self.other.get(self.post + "delete/").status_code, 403)
        self.assertEqual(self.admin.post(self.post + "edit/", self.fields).status_code, 403)
        self.assertEqual(self.client.get("/forum/?project=other").status_code, 404)
        other = ForumPost.objects.create(project="other", author=self.owner, **self.fields)
        self.assertEqual(self.admin.get(f"/forum/{other.pk}/").status_code, 404)
        self.assertEqual(self.admin.post(f"/forum/posts/{other.pk}/delete/").status_code, 404)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(self.url, {"body": "Oops"}).status_code, 403)

    def test_pins_are_ordered_only_by_pin_time_and_new_pins_come_first(self):
        def action(post, verb):
            response = self.admin.post(f"/forum/{post.pk}/moderate/", {"action": verb})
            self.assertEqual(response.status_code, 302)

        first = self.thread
        second = ForumPost.objects.create(author=self.owner, **{**self.fields, "title": "Second"})
        third = ForumPost.objects.create(author=self.owner, **{**self.fields, "title": "Third"})
        with patch("arena.forum.timezone.now", return_value=timezone.now()):
            action(second, "pin")
            action(first, "pin")
            action(second, "pin")
            self.assertEqual(self.order(), [first.title, second.title, third.title])
            self.admin.post("/forum/new/", {**self.fields, "pin": "on", "title": "Fourth"})
        self.other.post(f"/forum/{second.pk}/", {"body": "latest"})
        self.assertEqual(self.order(), ["Fourth", first.title, second.title, third.title])
        action(first, "unpin")
        self.assertEqual(self.order(), ["Fourth", second.title, third.title, first.title])
        action(first, "pin")
        self.assertEqual(self.order(), [first.title, "Fourth", second.title, third.title])

    def test_replies_search_quotes_and_deletion(self):
        self.other.post(self.url, {"body": "Try D5 🎉"})
        reply = self.thread.replies.get()
        self.assertEqual(self.order("/forum/?q=d5"), [self.thread.title])
        self.assertEqual(self.order("/forum/?q=second"), [self.thread.title])
        self.assertEqual(self.order("/forum/?category=feedback"), [])
        self.assertEqual(self.other.get("/forum/?mine=1").context["pages"].paginator.count, 1)
        self.assertEqual(self.other.post(self.url + f"?reply={self.thread.pk}", {"body": "x"}).status_code, 404)
        self.author.post(self.url + f"?reply={reply.pk}", {"body": "Thanks!"})
        self.assertContains(self.client.get(self.url), "@second")
        self.assertEqual(self.author.post(self.post + "delete/", {"revision": 0}).status_code, 403)
        url = f"/forum/posts/{reply.pk}/delete/"
        self.assertEqual(self.other.get(url).status_code, 200)
        self.assertEqual(self.other.post(url, {"revision": 0}).status_code, 302)
        self.assertIsNone(self.thread.replies.get().reply_to)
        self.assertNotContains(self.client.get(self.url), "Try D5")
        self.admin.post(self.url + "moderate/", {"action": "lock"})
        self.assertEqual(self.author.post(self.url, {"body": "x"}).status_code, 403)
        self.assertEqual(self.author.get(self.post + "edit/").status_code, 403)
        self.admin.post(self.url + "moderate/", {"action": "unlock"})
        self.assertEqual(self.other.post(self.url, {"body": "Hello!"}).status_code, 302)
        self.admin.post(self.post + "delete/", {"revision": 0})
        self.assertFalse(ForumPost.objects.exists())

    def test_html_escaped_and_edits_protected(self):
        url = self.post + "edit/"
        attack = '<script>alert("test")</script>'
        for changes in (
            {"body": " "},
            {"body": "\0"},
            {"title": "abc\ndef"},
            {"category": "x"},
            {"body": "x" * 10001},
        ):
            self.assertEqual(self.author.post(url, {**self.fields, **changes, "revision": 0}).status_code, 400)
        modified = {**self.fields, "title": attack, "body": attack + "\nhttps://example.org", "revision": 0}
        self.assertEqual(self.author.post(url, modified).status_code, 302)
        for path in (self.url, "/forum/", url):
            self.assertNotContains(self.author.get(path), attack)
        self.assertContains(self.author.get(self.url), "&lt;script&gt;")
        self.assertEqual(self.author.post(url, modified).status_code, 409)
        self.assertEqual(self.author.post(self.post + "delete/", {"revision": 0}).status_code, 409)
        self.assertEqual(self.author.post(self.post + "delete/", {"revision": 1}).status_code, 302)

    def test_reactions_and_rate_limits(self):
        url = self.post + "react/"
        self.assertEqual(self.author.post(url, {"emoji": "<img>"}).status_code, 400)
        for user in (self.author, self.other):
            self.assertEqual(user.post(url, {"emoji": "🎉"}).status_code, 302)
        self.assertContains(self.author.get(self.url), 'aria-label="庆祝 2" aria-pressed="true"')
        self.assertContains(
            self.other.post(url, {"emoji": "🎉"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"),
            'aria-label="庆祝 1" aria-pressed="false"',
        )
        self.assertEqual(ForumReaction.objects.get().user, self.owner)
        self.assertEqual(self.author.post("/forum/new/", self.fields).status_code, 409)
        AccessWindow.objects.update(attempts=100)
        self.assertEqual(self.author.post(self.url, {"body": "x"}).status_code, 429)
        self.assertEqual(self.author.post(url, {"emoji": "👍"}).status_code, 429)
        AccessWindow.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.author.post(self.url, {"body": "x"}).status_code, 302)

    def test_permalinks_keep_working_after_pagination_changes(self):
        ForumPost.objects.bulk_create(
            [ForumPost(thread=self.thread, author=self.owner, body=str(n)) for n in range(PAGE_SIZE)]
        )
        response = self.other.post(self.url, {"body": "page two"})
        post = self.thread.replies.latest("id")
        self.assertIn(f"page=2#post-{post.pk}", response.url)
        self.assertContains(self.client.get(response.url), "page two")
        self.thread.replies.earliest("id").delete()
        response = self.client.get(f"/forum/posts/{post.pk}/")
        self.assertIn(f"page=1#post-{post.pk}", response.url)


@override_settings(ADMIN_GITHUB_ID="937")
class ForumConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_simultaneous_pins(self):
        user = account_for(937, "moderator")
        gate = Barrier(2)

        def submit(pk):
            try:
                client = signed_in(user)
                gate.wait(timeout=10)
                return client.post(f"/forum/{pk}/moderate/", {"action": "pin"}).status_code
            finally:
                connections.close_all()

        ids = [
            ForumPost.objects.create(author=user, title=str(n), body="body", category="general").pk
            for n in range(2)
        ]
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(submit, ids)), [302, 302])
        pins = set(ForumPost.objects.values_list("pinned_at", flat=True))
        self.assertEqual(len(pins), 2)
        self.assertNotIn(None, pins)
