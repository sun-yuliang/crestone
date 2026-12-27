"""Run explicitly with manage.py test tools.check_ui. All data and browser state are temporary."""

import os
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from playwright.sync_api import expect, sync_playwright

from arena.github import account_for
from arena.ladder import claim, settle
from arena.models import Game, Job, Opening
from arena.projects import GOMOKU
from arena.test_agent import archive
from arena.test_similarity import reference, release
from arena.testing import sample_game, seed_book

OUTPUT = os.getenv("CRESTONE_UI_OUTPUT")


@override_settings(GITHUB_CLIENT_ID="", GITHUB_CLIENT_SECRET="")
class BrowserTests(StaticLiveServerTestCase):
    host = "127.0.0.1"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=root, QUEUE_DRAIN_FILE=root / "drain"))
        self.enterContext(patch("arena.similarity.enqueue"))
        seed_book(20)
        first = release("Strata", 2, author="stone-player")
        self.player = release("Strata", 3)
        self.other = release("Velvet", 9, author="a" * 39)
        self.owner = self.player.engine.owner
        self.owner.is_active = True
        self.owner.save()
        self.enterContext(self.settings(ADMIN_GITHUB_ID=str(self.owner.github.pk)))
        self.member = account_for(203, "new-player")
        self.history = f"/games/?engine={first.engine_id}&version={first.pk}"
        self.active = f"/games/?engine={self.player.engine_id}"
        for i in range(16):
            job = Job.objects.create(
                first=self.player, second=self.other, opening=Opening.objects.order_by("id")[i]
            )
            for black in (self.player, self.other):
                current = claim(1)
                self.assertEqual(job.pk, current.pk)
                game = sample_game(current.opening.moves, ("black", "white", "draw")[i % 3])
                game["ended_ms"] += i * 1000
                data = {"black": black.pk, "game": game}
                if game["reason"] == "five":
                    data["reports"] = {
                        "4": {"winrate": 0, "say": "好险！"},
                        "5": {"winrate": 78, "say": "My turn!"},
                    }
                self.assertEqual(settle(job.pk, str(current.lease), data), 200)
        self.replay = f"/games/{Game.objects.filter(reason='five').first().pk}/"
        self.draw = f"/games/{Game.objects.filter(reason='full').first().pk}/"
        release("cresto-hard", 10)
        release("S" * 32, 38)
        reference("Reference", 5)
        self.approval = self.pairing()
        self.decline = self.pairing()
        self.package = archive(b"sample", 1).read()
        self.sessions = {}
        for user in (self.owner, self.member):
            client = self.client_class()
            client.force_login(user)
            self.sessions[user.pk] = client.cookies["sessionid"].value
        self.errors = []
        self.browser = self.enterContext(sync_playwright()).chromium.launch(
            channel="chrome" if os.name == "nt" else None
        )
        self.addCleanup(self.browser.close)

    def pairing(self):
        result = self.client.post("/api/v2/devices/", {"project": GOMOKU, "platform": "Linux"})
        return urlsplit(result.json()["verification_url"]).path

    def session(self, width, lang="zh", theme="light", user=None):
        mobile = width < 768
        ctx = self.browser.new_context(
            viewport={"width": width, "height": 844 if mobile else 960}, is_mobile=mobile, has_touch=mobile
        )
        self.addCleanup(ctx.close)
        # Suppress all off-site requests, including avatars and real OAuth.
        ctx.route(
            "**/*", lambda r: r.continue_() if r.request.url.startswith(self.live_server_url + "/") else r.abort()
        )
        cookies = {"lang": lang}
        if user:
            cookies["sessionid"] = self.sessions[user.pk]
        ctx.add_cookies([{"name": k, "value": v, "url": self.live_server_url} for k, v in cookies.items()])
        page = ctx.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda e: self.errors.append((page.url, str(e))))
        page.add_init_script(f"""if (!localStorage.getItem("crestone-theme")) localStorage.setItem("crestone-theme", "{theme}");
            Object.defineProperty(navigator, "clipboard", {{value: {{
              writeText: async text => {{window.copied = text;}}
            }}}});""")
        return page

    def visit(self, page, path):
        self.assertEqual(page.goto(self.live_server_url + path).status, 200)
        self.assertFalse(self.errors)
        self.assertEqual(page.locator(".github-avatar").count(), 0)

    def capture(self, page, name):
        if OUTPUT:
            page.screenshot(path=Path(OUTPUT) / f"{name}.png", full_page=True, animations="disabled")

    def test_pages(self):
        pages = {
            "ladder": "/",
            "games": "/games/?all=1",
            "active": self.active,
            "history": self.history,
            "replay": self.replay,
            "draw": self.draw,
            "author": f"/author/{self.owner.pk}/",
            "guide": "/guide/",
            "rules": "/rules/",
            "tutorial": "/tutorial/",
            "similarity": "/similarity/",
        }
        private = {"profile": "/profile/", "studio": "/studio/", "approve": self.approval, "book": "/openings/"}
        issues = []
        for width, lang, theme, signed_in in product((360, 1440), ("zh", "en"), ("light", "dark"), (False, True)):
            prefix = f"{width}-{lang}-{theme}-" + ("admin" if signed_in else "guest")
            page = self.session(width, lang, theme, self.owner if signed_in else None)
            for name, path in (pages | (private if signed_in else {"login": "/login/"})).items():
                self.visit(page, path)
                self.capture(page, f"{prefix}-{name}")
                defects = page.evaluate(
                    """([lang, theme]) => {
                    const root = document.documentElement;
                    const errors = [];
                    if (!root.lang.startsWith(lang) || root.dataset.theme !== theme) errors.push("locale");
                    if (root.scrollWidth > innerWidth + 1) errors.push("overflow " + root.scrollWidth);
                    const nav = document.querySelector(".primary-nav");
                    if (nav.scrollWidth > nav.clientWidth+1) errors.push("navigation width");
                    const ids = [...document.querySelectorAll("[id]")].map(el => el.id);
                    if (new Set(ids).size !== ids.length) errors.push("duplicate IDs");
                    for (const el of document.querySelectorAll(".board")) {
                      const r = el.getBoundingClientRect();
                      if (r.width && Math.abs(r.width-r.height) > 1) errors.push("board ratio");
                      for (const ref of el.querySelectorAll("use")) {
                        if (!document.getElementById(ref.getAttribute("href").slice(1))) errors.push("stone");
                      }
                    }
                    for (const el of document.querySelectorAll(".card:not(.scroll),button,.panel,.turn-info,.visits, .rule-menu, .chart-head, .section-title, .patterns, .move-grid, .score-line")) {
                      if (el.clientWidth && el.scrollWidth > el.clientWidth+2)
                        errors.push(el.className + " +" + (el.scrollWidth-el.clientWidth));
                    }
                    return [...new Set(errors)];
                }""",
                    [lang, theme],
                )
                if defects:
                    issues.append((prefix, name, defects))
            page.context.close()
        self.assertEqual(self.errors, [])
        self.assertEqual(issues, [], issues)

    def test_guest(self):
        page = self.session(390, "en", "dark")
        self.visit(page, "/")
        page.click("#theme")
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.click("#language")
        expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.click(".project-picker summary")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Escape")
        expect(page.locator(".project-picker")).not_to_have_attribute("open", "")
        page.fill("#ladder-search", "absent")
        expect(page.locator("#no-results")).to_be_visible()
        page.fill("#ladder-search", "@stone-player")
        expect(page.locator("#ranking tbody tr:visible")).to_have_count(1)
        page.click("#broadcast-toggle")
        expect(page.locator(".broadcast:visible")).to_have_count(6)
        page.click("#broadcast-toggle")
        expect(page.locator(".broadcast:visible")).to_have_count(3)
        self.visit(page, "/studio/")
        self.assertIn("/login/", page.url)
        self.visit(page, "/guide/")
        for button in page.locator("button[data-copy]").all():
            button.click()
            self.assertTrue(page.evaluate("window.copied.includes('/agent.txt')"))
        page.evaluate("() => {navigator.clipboard.writeText = async () => {throw Error()}}")
        page.click("#copy-prompt")
        expect(page.locator(".copy-help").first).to_be_visible()
        page.click("#validation summary")
        self.visit(page, "/rules/")
        for anchor in page.locator(".rule-menu nav a").all():
            anchor.click()
        for summary in page.locator("main summary").all():
            summary.click()
        self.visit(page, "/tutorial/")
        page.click(".chapter-toggle")
        page.click(".rule-menu a[href='#tactics']")
        page.click("[data-choice=H9]")
        expect(page.locator("[data-choice=H9]")).to_have_class("tried")
        page.click("[data-choice=H8]")
        for _ in range(4):
            page.click(".tactic-lab [data-next]")
        expect(page.locator(".tactic-lab .winning-line line")).to_have_count(1)
        page.click(".variation button:first-child")
        page.click(".tactic-lab [data-reset]")
        for switch in page.locator(".game-lab .switches button").all():
            switch.click()
            page.click(".game-lab [data-prev]")
            page.click(".game-lab [data-next]")
            page.locator(".game-lab input").press("End")
            expect(page.locator(".game-lab .board:visible .winning-line line")).to_have_count(1)
            page.click(".game-lab [data-reset]")
        for switch in page.locator(".tree-lab .switches button").all():
            switch.click()
            page.locator(".tree-lab input").press("Home")
            page.locator(".tree-lab input").press("End")
        page.click("[data-simulate]")
        page.locator(".mcts-lab input").press("Home")
        page.click("[data-restart]")
        expect(page.locator(".visits .picked b").first).to_have_text("B")
        self.assertFalse(self.errors)

    def test_results_and_replay(self):
        for width, lang in ((1440, "zh"), (320, "en")):
            page = self.session(width, lang)
            self.visit(page, "/games/")
            page.click(".pagination a")
            expect(page.locator(".matches tbody tr")).to_have_count(2)
            page.fill("input[name=q]", "Strata")
            page.press("input[name=q]", "Enter")
            picker = page.locator("select[name=version]")
            expect(picker).to_have_value(str(self.player.pk))
            chart = page.locator('[data-series="release-points"]')
            chart.press("Home")
            chart.press("Enter")
            expect(picker).not_to_have_value(str(self.player.pk))
            picker.select_option(str(self.player.pk))
            expect(page.locator(".nearby .name").first).to_be_visible()
            page.locator(".nearby .name").first.click()
            expect(page.locator("#history")).to_have_attribute("open", "")
            page.select_option("select[name=result]", "win")
            expect(page.locator(".matches .win")).to_have_count(11)
            page.fill("[name=opponent]", "")
            expect(page.locator("input[name=against]")).to_have_count(0)
            page.route("**/games/?**", lambda route: route.abort())
            page.select_option("select[name=result]", "loss")
            expect(page.locator("[role=alert]")).to_be_visible()
            expect(page.locator("select[name=result]")).to_have_value("win")
            page.unroute("**/games/?**")
            page.locator(".replay-link").first.click()
            expect(page.locator(".move-log")).to_be_visible()
            page.click("#back-to-games")
            expect(page.locator("select[name=result]")).to_have_value("win")
            self.visit(page, self.replay)
            self.capture(page, f"{width}-replay")
            expect(page.locator(".winning-line line")).to_have_count(1)
            page.click("[data-action=first]")
            expect(page.locator(".piece:visible")).to_have_count(1)
            page.click("[data-action=prev]")
            expect(page.locator(".piece:visible")).to_have_count(0)
            page.click("[data-action=next]")
            page.click("#opening-jump")
            expect(page.locator("#ply")).to_have_text("3")
            page.keyboard.press("ArrowRight")
            expect(page.locator("#ply")).to_have_text("4")
            expect(page.locator(".estimates strong")).to_have_text(["—", "0%"])
            expect(page.locator(".remarks span")).to_have_text(["", "好险！"])
            page.click(".speech-switch")
            expect(page.locator(".log-say").first).to_be_hidden()
            expect(page.locator(".remarks")).to_be_hidden()
            expect(page.locator(".estimates")).to_be_visible()
            page.click(".speech-switch")
            expect(page.locator(".remarks span").last).to_have_text("好险！")
            page.hover(".board")
            page.mouse.wheel(0, 80)
            expect(page.locator("#ply")).to_have_text("3")
            expect(page.locator(".estimates strong")).to_have_text(["—", "—"])
            expect(page.locator(".remarks span")).to_have_text(["", ""])
            page.locator("#timeline").press("End")
            expect(page.locator(".winning-line line")).to_have_count(1)
            page.click(".number-switch")
            expect(page.locator(".piece text").first).to_be_hidden()
            page.select_option("#speed", "4")
            page.click("[data-action=play]")
            expect(page.locator("#ply")).to_have_text("1")
            page.click("[data-action=play]")
            page.click("[data-ply='6']")
            expect(page.locator("#ply")).to_have_text("6")
            page.click("[data-action=last]")
            expect(page.locator(".winning-line line")).to_have_count(1)
            self.visit(page, self.draw)
            expect(page.locator(".piece:visible")).to_have_count(225)
            expect(page.locator(".winning-line line")).to_have_count(0)
            page.click(".number-switch")
            expect(page.locator(".piece text").last).to_be_visible()
            self.visit(page, "/similarity/")
            page.locator(".score-open").first.click()
            expect(page.locator("dialog")).to_be_visible()
            self.capture(page, f"{width}-evidence")
            page.keyboard.press("Escape")
            page.locator(".score-open").last.click()
            page.click("dialog button")
            page.click(".method summary")
            page.fill("input[name=q]", "@stone-player")
            page.press("input[name=q]", "Enter")
            expect(page.locator(".comparison tbody tr")).to_have_count(1)
            page.click(".clear-games")
            expect(page.locator(".comparison tbody tr")).to_have_count(4)
            page.context.close()
        self.assertFalse(self.errors)

    @override_settings(GITHUB_CLIENT_ID="test", GITHUB_CLIENT_SECRET="test")
    def test_sign_in(self):
        page = self.session(390, "zh")
        self.visit(page, "/studio/")
        self.capture(page, "login-ready")
        # Read the local redirect with a browser API request. Never leave loopback.
        with patch("arena.github.identify", return_value=(203, "new-player")):
            for cancel in (True, False):
                token = page.locator("main input[name=csrfmiddlewaretoken]").input_value()
                response = page.request.post(
                    self.live_server_url + "/login/github/",
                    form={"next": "/studio/", "csrfmiddlewaretoken": token},
                    max_redirects=0,
                )
                self.assertEqual(response.status, 302)
                target = urlsplit(response.headers["location"])
                self.assertEqual(target.hostname, "github.com")
                params = {"state": parse_qs(target.query)["state"][0]}
                params.update({"error": "access_denied"} if cancel else {"code": "test"})
                self.visit(page, "/login/github/callback/?" + urlencode(params))
                if cancel:
                    expect(page.locator("[role=alert]")).to_be_visible()
                    self.capture(page, "login-cancelled")
        expect(page.locator("#submission")).to_be_visible()
        expect(page.locator(".account-link")).to_contain_text("new-player")

    def test_accounts(self):
        page = self.session(390, "en", "dark", self.member)
        self.visit(page, "/games/")
        expect(page.locator(".games h1")).to_have_text("My results")
        for code, url in ((403, "/openings/"), (404, "/games/999999999/")):
            self.assertEqual(page.goto(self.live_server_url + url).status, code)
            expect(page.locator("main h1")).to_be_visible()
            self.capture(page, f"error-{code}")
        self.visit(page, self.decline)
        page.click("button[value=deny]")
        expect(page.locator("#reports")).to_contain_text("Access declined")
        self.assertEqual(page.goto(self.live_server_url + self.decline).status, 404)
        self.capture(page, "expired")
        page.context.close()
        page = self.session(1440, "en", "light", self.owner)
        self.visit(page, "/")
        page.check("#broadcast-mine")
        page.uncheck("#broadcast-mine")
        self.visit(page, "/openings/")
        page.click(".copy-moves")
        self.assertTrue(page.evaluate("window.copied.startsWith('A15')"))
        page.click(".number-switch")
        page.click(".book-paging [rel=next]")
        expect(page.locator(".number-switch")).to_have_attribute("aria-pressed", "false")
        page.click(".book-paging [rel=prev]")
        page.locator(".book-index a").last.click()
        page.click(".score-sheet summary")
        self.visit(page, self.approval)
        page.click("button[value=approve]")
        expect(page.locator("#reports")).to_contain_text("is paired")
        page.click(".account-link")
        page.click(".device-entry button")
        expect(page.locator("#devices")).to_contain_text("Access revoked")
        page.fill("[name=engine_name]", "Velvet")
        page.click("#engine-name button")
        expect(page.locator("[role=alert]")).to_be_visible()
        page.fill("[name=engine_name]", "Granite")
        page.click("#engine-name button")
        expect(page.locator("[role=status]")).to_contain_text("saved")
        self.visit(page, "/studio/")
        package = {"name": "engine.tar.gz", "mimeType": "application/gzip", "buffer": self.package}
        page.set_input_files("input[type=file]", {**package, "name": "bad.gz"})
        page.click("#submission button")
        expect(page.locator("[role=alert]")).to_be_visible()
        page.set_input_files("input[type=file]", package)
        page.route("**/submit/", lambda r: r.abort(), times=1)
        page.click("#submission button")
        expect(page.locator("[role=alert]")).to_contain_text("unknown")
        page.click("#submission button")
        expect(page.locator("#reports")).to_have_attribute("data-pending", "")
        expect(page.locator("#submission button")).to_be_disabled()
        with page.expect_download() as saved:
            page.locator(".submission a[href^='/download/']").first.click()
        self.assertEqual(saved.value.path().read_bytes(), self.package)
        self.visit(page, "/profile/")
        page.click("form[action='/logout/'] button")
        expect(page.locator(".github-login")).to_be_visible()
        self.assertFalse(self.errors)
