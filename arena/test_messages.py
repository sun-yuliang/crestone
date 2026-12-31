from django.test import TestCase, override_settings

from .ladder import claim, settle
from .models import Game
from .testing import activate, sample_game, seed_book


@override_settings(MUTED_ENGINES=set(), BLOCKED_PHRASES=[])
class ReportTests(TestCase):
    def setUp(self):
        self.a, self.b = activate("Orange"), activate("Pear")
        seed_book(2)

    def store(self, black, reports):
        job = claim(1)
        game = sample_game(job.opening.moves, "black")
        data = {"game": game, "black": black.pk, "reports": reports}
        self.assertEqual(settle(job.pk, str(job.lease), data), 200)
        stored = Game.objects.get(job=job, black=black)
        self.assertEqual(stored.record["moves"], game["moves"])
        return stored

    def test_only_verified_moves_and_valid_fields_survive(self):
        first = self.store(
            self.a,
            {
                "3": {"say": "book"},
                "4": {"winrate": True, "say": "一二三四五六七八九", "side": "black"},
                "5": {"winrate": 0, "say": "</script>"},
                "6": {"winrate": 100, "say": ["bad"]},
                "7": {"winrate": 98.5},
                "8": {"winrate": -1},
                "9": {"winrate": 101},
                "10": {"winrate": "20"},
                "11": "bad",
                "013": {"say": "alias"},
                "14": {"say": "late"},
            },
        )
        self.assertEqual(
            first.record["reports"], {"4": {"say": "一二三四五六七八"}, "5": {"winrate": 0}, "6": {"winrate": 100}}
        )
        second = self.store(self.b, ["invalid"])
        self.assertNotIn("reports", second.record)
        for version in (self.a, self.b):
            version.engine.refresh_from_db()
            self.assertEqual((version.engine.games, version.engine.rating), (2, 1500))
        self.assertNotContains(self.client.get(f"/games/{second.pk}/"), "move-reports")

    def test_public_feed_and_replay_obey_current_moderation_for_both_colors(self):
        reports = {"4": {"say": "Try me!", "winrate": 78}, "5": {"say": "No way", "winrate": 62}}
        first = self.store(self.a, reports)
        path = f"/games/{first.pk}/"
        self.assertEqual(self.client.get("/broadcasts/").json()["games"][0]["reports"], reports)
        self.assertEqual(self.client.get(path).status_code, 404)
        second = self.store(self.b, reports)
        self.assertEqual(self.client.get(path).context["reports"], reports)
        with self.settings(MUTED_ENGINES={str(self.b.engine_id)}):
            expected = {"4": {"winrate": 78}, "5": reports["5"]}
            self.assertEqual(self.client.get(path).context["reports"], expected)
            self.assertNotContains(self.client.get(path), "Try me!")
            self.assertNotContains(self.client.get(f"/games/{second.pk}/"), "No way")
            self.assertEqual(self.client.get("/broadcasts/").json()["games"][1]["reports"], expected)
        with self.settings(BLOCKED_PHRASES=["tryme"]):
            self.assertNotContains(self.client.get("/"), "Try me!")
            self.assertContains(self.client.get(path), "No way")
        with self.settings(MUTED_ENGINES={"*"}):
            self.assertNotContains(self.client.get("/broadcasts/"), "No way")
            self.assertEqual(self.client.get(path).context["reports"], {"4": {"winrate": 78}, "5": {"winrate": 62}})
        first.refresh_from_db()
        self.assertEqual(first.record["reports"], reports)

    def test_page_language_fallback_and_public_refresh_without_cookies(self):
        reports = {
            "4": {"say": "Gotcha!", "say_cn": "你上当了。", "winrate": 78},
            "5": {"say": "English only"},
            "6": {"say_cn": "中文独白"},
            "7": {"say": "旧发言", "say_cn": "<invalid>"},
        }
        first = self.store(self.a, reports)
        self.store(self.b, {})
        self.assertEqual(first.record["reports"]["4"], reports["4"])
        self.assertEqual(first.record["reports"]["7"], {"say": "旧发言"})
        path = f"/games/{first.pk}/"
        for lang, comment in [("en", "Gotcha!"), ("zh", "你上当了。")]:
            expected = {
                "4": {"say": comment, "winrate": 78},
                "5": {"say": "English only"},
                "6": {"say": "中文独白"},
                "7": {"say": "旧发言"},
            }
            self.client.cookies["lang"] = lang
            page = self.client.get("/")
            self.assertContains(page, f"&amp;lang={lang}")
            self.assertEqual(page.context["broadcast"]["games"][1]["reports"], expected)
            self.assertEqual(self.client.get(path).context["reports"], expected)
            del self.client.cookies["lang"]
            feed = self.client.get("/broadcasts/", {"lang": lang}).json()
            self.assertEqual(feed["games"][1]["reports"], expected)
        with self.settings(BLOCKED_PHRASES=["上当"]):
            self.assertEqual(self.client.get(path).context["reports"]["4"], {"winrate": 78})
        with self.settings(MUTED_ENGINES={str(self.b.engine_id)}):
            self.assertNotContains(self.client.get(path), "中文独白")
            self.assertNotContains(self.client.get("/broadcasts/?lang=en"), "Gotcha!")

    def test_public_instructions(self):
        for lang in ("zh", "en"):
            self.client.cookies["lang"] = lang
            for path in ("/guide/", "/rules/", "/agent.txt"):
                page = self.client.get(path)
                for text in (
                    "MESSAGE WINRATE 78",
                    "MESSAGE SAY Gotcha!",
                    "MESSAGE SAY_CN 你上当了。",
                    "7,8",
                    "UTF-8",
                    "100",
                    "16",
                ):
                    self.assertContains(page, text)
                english = lang == "en" or path == "/agent.txt"
                if path != "/agent.txt":
                    self.assertContains(page, "key moments" if english else "关键时刻")
                self.assertNotContains(page, "3 comments" if english else "最多 3 句")
                self.assertNotContains(page, "next 5 moves" if english else "5 手不发言")
                self.assertContains(page, "3 seconds" if english else "3 秒")
            self.assertContains(self.client.get("/rules/"), "公开发言" if lang == "zh" else "Public comments")
