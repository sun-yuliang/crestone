"""Run explicitly with manage.py test tools.check_ui. All data and browser state are temporary."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.test import override_settings
from playwright.sync_api import expect, sync_playwright

from arena.github import account_for
from arena.ladder import claim, settle
from arena.models import Engine, Game, Job, Opening, Version
from arena.projects import GOMOKU
from arena.test_agent import archive
from arena.test_similarity import reference, release
from arena.testing import sample_game, seed_book
from worker.gomoku import PLAY_PASSED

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
        for opponent in (self.player, self.other):
            opponent.play_check = PLAY_PASSED
            opponent.save(update_fields=["play_check"])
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

    def test_audit(self):
        from arena.audit import HOUR, hour_of
        from arena.models import AuditHour, AuditMember

        def seed_activity():
            current = hour_of(datetime.now(UTC))
            AuditHour.objects.all().delete()
            for i in range(48):
                hour = current - (48 - i) * HOUR
                slot = AuditHour.objects.create(hour=hour, project=GOMOKU, first_seen=hour, peak=i % 2 + 1)
                AuditMember.objects.create(
                    slot=slot, user=self.member, seen=hour, starts=i % 8, moves=i * 3, played=True
                )
            connections.close_all()

        self.enterContext(ThreadPoolExecutor(max_workers=1)).submit(seed_activity).result()
        page = self.session(1440, "zh", "dark", self.owner)
        self.visit(page, "/admin/")
        page.locator('.section-nav a[href^="/admin/audit/"]').click()
        expect(page.locator(".primary-nav a[aria-current]")).to_have_text("管理")
        expect(page.locator(".plot svg")).to_have_count(3)
        expect(page.locator("#audit-play .plot")).to_have_attribute("aria-valuemax", "167")
        page.locator('[data-mode="averages"]').click()
        expect(page.locator("#audit-play .plot")).to_have_attribute("aria-valuemax", "23")
        plot = page.locator("#audit-play .plot")
        plot.press("Home")
        expect(plot.locator(".plot-tip")).to_contain_text("00:00")
        page.locator('[data-key="moves"]').click()
        expect(plot.locator("path")).to_have_count(4)
        page.locator(".audit-period a").first.click()
        expect(plot).to_have_attribute("aria-valuemax", "23")
        self.capture(page, "audit-desktop")
        self.visit(page, "/admin/audit/?days=30")
        expect(plot).to_have_attribute("aria-valuemax", "719")
        page.set_viewport_size({"width": 320, "height": 844})
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 1)
        self.capture(page, "audit-mobile")
        self.assertFalse(self.errors)

    def test_forum(self):
        admin = self.session(1440, user=self.owner)
        self.visit(admin, "/admin/")
        admin.locator('.section-nav a[href^="/openings/"]').click()
        expect(admin.locator(".primary-nav a[aria-current]")).to_have_text("管理")
        admin.locator('.section-nav a[href^="/admin/?"]').click()
        expect(admin.locator(".section-nav a[aria-current]")).to_have_text("公告")
        admin.locator('.primary-nav a[href^="/forum/"]').click()
        admin.get_by_role("link", name="发帖", exact=True).click()
        admin.locator('select[name="category"]').select_option("games")
        admin.locator('input[name="title"]').fill("这盘棋的转折点在哪一手？")
        admin.locator("#body").fill("欢迎大家一起复盘。")
        admin.locator(".emoji-palette button").first.click()
        admin.locator('input[name="pin"]').check()
        admin.get_by_role("button", name="发布帖子").click()
        expect(admin.locator(".pin-tag")).to_have_text("置顶")
        expect(admin.locator(".post-body")).to_contain_text("👍")
        path = urlsplit(admin.url).path
        player = self.session(360, "en", "dark", self.member)
        self.visit(player, path)
        expect(player.locator(".thread-mod")).to_have_count(0)
        player.locator("#body").fill("Could we look at move 17?")
        player.locator(".reactions button").first.click()
        expect(player.locator(".reactions button").first).to_have_attribute("aria-pressed", "true")
        expect(player.locator("#body")).to_have_value("Could we look at move 17?")
        player.get_by_role("button", name="Post reply").click()
        expect(player.locator(".reply-list .post-body")).to_contain_text("move 17")
        player.locator(".reply-list .share-post").click()
        expect(player.locator(".reply-list .share-post")).to_have_text("Copied")
        self.assertIn("/forum/posts/", player.evaluate("window.copied"))
        self.visit(admin, path)
        admin.locator("#body").fill("第 17 手之后，白棋还有机会。")
        admin.locator(".reply-list .reply-link").click()
        expect(admin.locator("#quote-preview")).to_contain_text("move 17")
        admin.get_by_role("button", name="发布回复").click()
        expect(admin.locator(".reply-list .quote")).to_contain_text("move 17")
        self.capture(admin, "forum-topic")
        player.reload()
        expect(player.locator(".reply-list .quote")).to_contain_text("move 17")
        self.capture(player, "forum-mobile")
        player.locator(".reply-list .post-links").first.get_by_text("Edit").click()
        player.locator("#body").fill("A" * 300)
        player.get_by_role("button", name="Save changes").click()
        expect(player.locator(".reply-list .post-body").first).to_have_text("A" * 300)
        for width in (320, 360, 480, 641, 960):
            player.set_viewport_size({"width": width, "height": 850})
            self.assertLessEqual(player.evaluate("document.documentElement.scrollWidth - innerWidth"), 1)
        admin.locator("button[value=lock]").click()
        expect(admin.locator(".lock-tag")).to_be_visible()
        player.reload()
        expect(player.locator("#body")).to_have_count(0)
        self.visit(admin, "/forum/")
        expect(admin.locator(".thread-count")).to_contain_text("2")
        self.capture(admin, "forum-list")
        admin.locator("button[value=unpin]").click()
        expect(admin.locator(".pin-tag")).to_have_count(0)
        self.visit(player, "/forum/")
        player.locator("input[name=q]").fill("第 17 手")
        player.locator(".forum-search button").click()
        expect(player.locator(".thread-summary")).to_have_count(1)
        self.assertFalse(self.errors)

    def test_site_banner(self):
        guest = self.session(360, theme="dark")
        self.visit(guest, "/rules/")
        notice = guest.locator("#site-banner")
        expect(notice).to_be_hidden()
        editor = self.session(1440, user=self.owner)
        self.visit(editor, "/openings/")
        editor.locator('.primary-nav a[href^="/admin/"]').click()
        text = editor.locator("#notice-1")
        publish = editor.locator('button[value="publish"]')
        expect(publish).to_be_disabled()
        label = "Updates <b>&</b> " + "A" * 140
        text.fill(label)
        expect(editor.locator(".banner-preview [data-banner-text]")).to_have_text(label)
        self.capture(editor, "banner-preview")
        publish.click()
        expect(editor.locator("#site-banner [data-banner-text]")).to_have_text(label)
        guest.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
        expect(notice).to_have_text("公告 " + label, use_inner_text=True)
        self.assertEqual(notice.locator("b").count(), 0)
        self.assertTrue(guest.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.capture(guest, "banner-guest")
        text.fill("Updated event")
        publish.click()
        expect(editor.locator("#site-banner")).to_contain_text("Updated event")
        self.visit(guest, "/games/?all=1")
        expect(notice).to_contain_text("Updated event")
        editor.set_viewport_size({"width": 360, "height": 800})
        editor.locator("#add-notice").click()
        expect(publish).to_be_disabled()
        editor.locator("#notice-2").fill("New opening")
        editor.locator('[data-move="up"]').last.click()
        expect(editor.locator(".banner-preview bdi")).to_have_text(["New opening", "Updated event"])
        editor.locator("[data-remove]").first.click()
        expect(text).to_have_value("Updated event")
        editor.locator("#undo-notice").click()
        self.capture(editor, "notices-mobile")
        publish.click()
        expect(editor.locator("#site-banner bdi")).to_have_text(["New opening", "Updated event"])
        guest.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
        expect(notice.locator("bdi")).to_have_text(["New opening", "Updated event"])
        text.clear()
        editor.locator('button[value="withdraw"]').click()
        expect(editor.locator("#site-banner")).to_be_hidden()
        expect(text).to_have_value("New opening")
        guest.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
        expect(notice).to_be_hidden()
        expect(notice.locator("[data-banner-text]")).to_have_count(0)
        self.assertFalse(self.errors)

    def test_mobile_ladder_and_submissions(self):
        def history():
            try:
                Version.objects.bulk_create(
                    [Version(engine_id=self.player.engine_id, status="timeout") for _ in range(100)]
                )
            finally:
                connections.close_all()

        self.enterContext(ThreadPoolExecutor(max_workers=1)).submit(history).result()
        page = self.session(360, user=self.owner)
        self.visit(page, "/")
        for width in (320, 360, 390, 480):
            page.set_viewport_size({"width": width, "height": 800})
            for row in page.locator("#ranking .engine-identity:has(.challenge)").all():
                button = row.locator(".challenge").bounding_box()
                name = row.locator(".name").bounding_box()
                self.assertLess(abs(name["y"] - button["y"]), 10)
                self.assertLessEqual(name["x"] + name["width"], button["x"])
            if OUTPUT:
                page.locator("#standing-results").screenshot(path=Path(OUTPUT) / f"ranking-{width}.png")
        page.set_viewport_size({"width": 360, "height": 800})
        self.visit(page, "/studio/")
        expect(page.locator(".submission")).to_have_count(10)
        page.locator(".submission-pages").first.get_by_text("2", exact=True).click()
        expect(page.locator(".report-range")).to_contain_text("11–20")
        expect(page.locator(".submission-pages [aria-current]").first).to_have_text("2")
        self.assertTrue(page.url.endswith("#submissions"))
        page.locator(".submission-pages").last.get_by_text("11", exact=True).click()
        expect(page.locator(".submission")).to_have_count(2)
        expect(page.locator(".submission").first).to_contain_text("参赛中")
        self.capture(page, "submission-last")
        self.assertFalse(self.errors)

    def test_administrator_navigation_breakpoints(self):
        issues = []
        for lang in ("zh", "en"):
            page = self.session(1440, lang=lang, user=self.owner)
            self.visit(page, "/admin/")
            for width in (320, 360, 480, 481, 640, 641, 760, 791, 970, 1100, 1101, 1171, 1280, 1440):
                page.set_viewport_size({"width": width, "height": 850})
                overflow = page.evaluate(
                    """() => {
                        const nav = document.querySelector(".primary-nav");
                        return Math.max(nav.scrollWidth - nav.clientWidth, nav.scrollHeight - nav.clientHeight,
                                        document.documentElement.scrollWidth - innerWidth);
                    }"""
                )
                if overflow > 1:
                    issues.append((lang, width, overflow))
            page.context.close()
        self.assertEqual(issues, [])

    def test_pages(self):
        pages = {
            "ladder": "/",
            "play": "/play/",
            "games": "/games/?all=1",
            "active": self.active,
            "history": self.history,
            "replay": self.replay,
            "draw": self.draw,
            "author": f"/author/{self.owner.pk}/",
            "guide": "/guide/",
            "rules": "/rules/",
            "forum": "/forum/",
            "similarity": "/similarity/",
        }
        private = {
            "profile": "/profile/",
            "studio": "/studio/",
            "approve": self.approval,
            "book": "/openings/",
            "admin": "/admin/",
            "audit": "/admin/audit/",
        }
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
                    for (const el of document.querySelectorAll(".card:not(.scroll),button,.panel,.turn-info, .rule-menu, .chart-head, .section-title, .move-grid, .score-line")) {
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

    @override_settings(WORKER_TOKEN="browser")
    def test_challenge_and_play(self):
        headers = {"Authorization": "Bearer browser", "X-Lease": str(uuid4())}

        def pulse(**body):
            response = page.request.post(self.live_server_url + "/queue/play/poll/", data=body, headers=headers)
            self.assertEqual(response.status, 200)
            return response.json()

        for width in (1440, 360):
            page = self.session(width, "zh", "dark" if width == 1440 else "light", self.member)
            self.visit(page, "/")
            self.assertFalse(pulse()["job"])
            page.click('.challenge[aria-label="挑战 Velvet"]')
            expect(page.locator("#opponent")).to_have_value(str(self.other.engine_id))
            root = page.locator(".practice")
            expect(root).to_have_attribute("data-state", "setup")
            self.assertEqual(pulse()["keep"], [])
            self.capture(page, f"play-setup-{width}")
            page.click("#restart")
            expect(root).to_have_attribute("data-state", "human")
            expect(page.locator("#opponent")).to_be_enabled()
            expect(page.locator("#start, #resign")).to_have_count(0)
            expect(page.locator("#play-status")).to_contain_text("点击棋盘落子")
            self.assertEqual(len(pulse()["keep"]), 1)
            self.capture(page, f"play-ready-{width}")
            expect(page.locator("#undo")).to_be_disabled()
            expect(page.locator(".play-leave")).to_contain_text("重新排队")
            board = page.locator(".board")
            x, y = board.evaluate("""svg => {
                const p = new DOMPoint(7,7).matrixTransform(svg.querySelector(".grid").getScreenCTM());
                return [p.x, p.y];
            }""")
            if width == 360:
                page.touchscreen.tap(x, y)
            else:
                page.mouse.move(x, y)
                expect(board).to_have_css("cursor", "default")
                expect(board.locator(".preview")).to_have_count(0)
                page.mouse.click(x, y)
            expect(root).to_have_attribute("data-state", "queued")
            task = pulse(ready=True)["job"]
            self.assertEqual(task["moves"], [[7, 7]])
            report = {"say_cn": "好险", "winrate": 58, "depth": 9, "nodes": 1234}
            pulse(task=task, progress=report)
            expect(root).to_have_attribute("data-state", "thinking")
            expect(page.locator(".remarks")).to_contain_text("好险")
            expect(page.locator("#analysis")).to_contain_text("深度 9")
            pulse(task=task, result={"point": [6, 7], "ms": 406, "report": report})
            expect(root).to_have_attribute("data-state", "human")
            expect(page.locator(".move-grid")).to_contain_text("406 ms")
            badge = page.locator(".engine-side .estimates")
            expect(page.locator(".rate-switch")).to_have_text("自评")
            expect(badge.locator("span")).to_have_text("自评")
            expect(badge).to_have_attribute("title", "引擎自己估计的获胜概率")
            expect(badge).to_contain_text("58%")
            self.capture(page, f"challenge-{width}")
            page.click(".rate-switch")
            expect(badge).to_be_hidden()
            expect(page.locator(".log-rate")).to_be_hidden()
            expect(page.locator(".log-say")).to_be_visible()
            page.click(".speech-switch")
            expect(page.locator(".log-say")).to_be_hidden()
            page.click(".rate-switch")
            expect(badge).to_be_visible()
            expect(page.locator(".log-rate")).to_be_visible()
            expect(page.locator(".log-say")).to_be_hidden()
            page.click(".speech-switch")
            page.select_option("#opponent", str(self.player.engine_id))
            expect(page.locator("#confirm-title")).to_contain_text("Strata")
            self.capture(page, f"play-switch-{width}")
            page.keyboard.press("Escape")
            expect(page.locator("#opponent")).to_have_value(str(self.other.engine_id))
            expect(page.locator(".intersections use")).to_have_count(2)
            page.click(".number-switch")
            expect(page.locator(".move-number").first).to_be_hidden()
            page.click(".speech-switch")
            expect(page.locator(".remarks")).to_be_hidden()
            for delta in (120, -120):
                self.assertTrue(
                    board.evaluate(
                        """(el, dy) => el.dispatchEvent(new WheelEvent(
                    "wheel", {deltaY: dy, bubbles: true, cancelable: true}
                ))""",
                        delta,
                    )
                )
            expect(page.locator(".intersections use")).to_have_count(2)
            page.mouse.click(x, y, button="right")
            expect(page.locator(".intersections use")).to_have_count(0)
            expect(badge).not_to_contain_text("58%")
            expect(page.locator(".move-grid > div")).to_have_count(0)
            page.mouse.click(x, y)
            expect(root).to_have_attribute("data-state", "queued")
            page.mouse.click(x, y, button="right")
            expect(page.locator(".intersections use")).to_have_count(0)
            expect(root).to_have_attribute("data-state", "human")
            page.mouse.click(x, y)
            expect(root).to_have_attribute("data-state", "queued")
            page.select_option("#opponent", str(self.player.engine_id))
            page.click("#confirm-play .primary")
            expect(root).to_have_attribute("data-state", "human")
            expect(page.locator("#opponent")).to_have_value(str(self.player.engine_id))
            expect(page.locator(".intersections use")).to_have_count(0)
            self.assertEqual(len(pulse()["keep"]), 1)
            page.mouse.click(x, y)
            expect(root).to_have_attribute("data-state", "queued")
            self.assertEqual(pulse(ready=True)["job"]["version"], self.player.pk)
            page.click("#restart")
            page.click("#confirm-play .primary")
            expect(root).to_have_attribute("data-state", "human")
            page.select_option("#opponent", str(self.other.engine_id))
            page.click("#confirm-play .primary")
            expect(page.locator(".engine-side")).to_contain_text("Velvet")
            page.click("[data-side='1']")
            expect(root).to_have_attribute("data-state", "queued")
            task = pulse(ready=True)["job"]
            self.assertEqual(task["moves"], [])
            pulse(task=task, result={"point": [7, 7], "ms": 10})
            expect(root).to_have_attribute("data-state", "human")
            expect(page.locator(".intersections use")).to_have_count(1)
            expect(page.locator("#undo")).to_be_disabled()
            expect(page.locator(".engine-side .black")).to_have_count(1)
            board.click(
                position={"x": board.bounding_box()["width"] * 0.34, "y": board.bounding_box()["height"] * 0.33}
            )
            expect(root).to_have_attribute("data-state", "queued")
            task = pulse(ready=True)["job"]
            pulse(task=task, progress={"say_cn": "试试", "winrate": 85})
            expect(root).to_have_attribute("data-state", "thinking")
            reply = pulse(task=task, result={"fault": "memory"})
            self.assertNotIn(task["id"], reply["keep"])
            expect(root).to_have_attribute("data-state", "done")
            expect(page.locator("#play-interruption")).to_contain_text("128 MiB")
            expect(page.locator("#play-interruption")).to_contain_text("棋盘和落子记录留在本页")
            expect(page.locator(".intersections use")).to_have_count(2)
            expect(page.locator(".move-grid > div")).to_have_count(2)
            expect(page.locator("#end-game")).to_contain_text("继续摆棋")
            self.capture(page, f"practice-memory-{width}")
            page.click("#restart")
            expect(root).to_have_attribute("data-state", "queued")
            task = pulse(ready=True)["job"]
            pulse(task=task, result={"point": [7, 7], "ms": 7})
            expect(root).to_have_attribute("data-state", "human")
            expect(page.locator("#play-interruption")).to_be_hidden()
            page.click("[data-side='0']")
            page.click("#confirm-play .primary")
            expect(root).to_have_attribute("data-state", "human")
            expect(page.locator(".intersections use")).to_have_count(0)
            board.click()
            expect(root).to_have_attribute("data-state", "queued")
            page.click("#end-game")
            page.click("#confirm-play .primary")
            expect(root).to_have_attribute("data-state", "setup")
            expect(page.locator("#play-status")).to_contain_text("自由摆棋")
            expect(page.locator(".intersections use")).to_have_count(1)
            self.assertEqual(pulse()["keep"], [])
            page.select_option("#opponent", str(self.player.engine_id))
            expect(root).to_have_attribute("data-state", "setup")
            self.assertEqual(pulse()["keep"], [])
            page.click("#restart")
            expect(root).to_have_attribute("data-state", "queued")
            self.assertEqual(len(pulse(ready=True)["job"]["moves"]), 1)
            expect(page.locator(".engine-side")).to_contain_text("Strata")
            self.visit(page, "/")
            page.context.close()
            self.assertFalse(self.errors)

    def test_local_setup_and_display_preferences(self):
        page = self.session(390, user=self.member)
        actions = []
        page.on(
            "request", lambda req: actions.append(req.post_data_json) if req.url.endswith("/play/action/") else None
        )
        self.visit(page, "/play/")
        root = page.locator(".practice")
        board = page.locator(".board")
        page.select_option("#opponent", str(self.other.engine_id))
        page.click("[data-side='1']")
        for x in range(5):
            for y in (7, 8):
                if (x, y) == (4, 8):
                    break
                point = board.evaluate(
                    """(svg, xy) => {
                    const p = new DOMPoint(...xy).matrixTransform(svg.querySelector(".grid").getScreenCTM());
                    return [p.x, p.y];
                }""",
                    [x + 5, y],
                )
                page.touchscreen.tap(*point)
        expect(board.locator(".intersections use")).to_have_count(9)
        expect(board.locator(".winning-line line")).to_have_count(1)
        expect(page.locator("#restart")).to_be_disabled()
        page.click("#undo")
        expect(board.locator(".intersections use")).to_have_count(8)
        expect(page.locator("#restart")).to_be_enabled()
        page.click("#clear-board")
        page.keyboard.press("Escape")
        expect(board.locator(".intersections use")).to_have_count(8)
        self.capture(page, "play-custom")
        page.click("#clear-board")
        page.click("#confirm-play .primary")
        expect(board.locator(".intersections use")).to_have_count(0)
        board.click()
        page.click(".speech-switch")
        page.click(".rate-switch")
        self.assertEqual(actions, [])
        page.click("#restart")
        expect(page.locator("#play-error")).to_contain_text("暂不可用")
        self.assertEqual(actions[0]["setup"], [[7, 7]])
        expect(root).to_have_attribute("data-state", "setup")
        expect(board.locator(".intersections use")).to_have_count(1)
        page.reload()
        for selector in (".speech-switch", ".rate-switch"):
            expect(page.locator(selector)).to_have_attribute("aria-pressed", "false")
        self.assertFalse(self.errors)

    def test_setup_without_opponents(self):
        self.enterContext(patch("arena.play.ranked_engines", return_value=Engine.objects.none()))
        page = self.session(360, "en", "dark", self.member)
        self.visit(page, "/play/")
        expect(page.locator("#opponent")).to_be_disabled()
        expect(page.locator("#restart")).to_be_disabled()
        page.locator(".board").click()
        expect(page.locator(".intersections use")).to_have_count(1)
        expect(page.locator("#play-status")).to_contain_text("White next")
        self.capture(page, "play-no-engines")
        page.click("#undo")
        expect(page.locator(".intersections use")).to_have_count(0)
        self.assertFalse(self.errors)

    @override_settings(WORKER_TOKEN="browser")
    def test_start_from_local_setup(self):
        page = self.session(1366, user=self.member)
        headers = {"Authorization": "Bearer browser", "X-Lease": str(uuid4())}

        def pulse(**data):
            return page.request.post(self.live_server_url + "/queue/play/poll/", data=data, headers=headers).json()

        self.visit(page, "/play/")
        board = page.locator(".board")
        for key in ("Enter", "ArrowLeft", "Enter", "ArrowDown", "Enter"):
            board.press(key)
        expect(page.locator(".play-leave")).to_contain_text("引擎先下")
        page.click("[data-side='1']")
        expect(page.locator(".play-leave")).to_contain_text("你先下")
        page.select_option("#opponent", str(self.other.engine_id))
        page.click("[data-side='0']")
        self.capture(page, "play-position")
        self.assertEqual(pulse()["keep"], [])
        page.click("#restart")
        expect(page.locator(".practice")).to_have_attribute("data-state", "queued")
        task = pulse(ready=True)["job"]
        self.assertEqual(task["moves"], [[7, 7], [6, 7], [6, 8]])
        expect(page.locator("#analysis")).to_be_empty()
        pulse(task=task, result={"point": [8, 8], "ms": 80, "report": {"winrate": 54}})
        expect(page.locator(".log-rate")).to_have_text("54%")
        expect(page.locator("#undo")).to_be_disabled()
        board.press("ArrowDown")
        board.press("Enter")
        expect(page.locator(".practice")).to_have_attribute("data-state", "queued")
        board.click(button="right")
        expect(page.locator(".intersections use")).to_have_count(4)
        expect(page.locator("#undo")).to_be_disabled()
        page.click("#end-game")
        page.click("#confirm-play .primary")
        expect(page.locator(".practice")).to_have_attribute("data-state", "setup")
        board.click(button="right")
        expect(page.locator(".intersections use")).to_have_count(3)
        self.assertFalse(self.errors)

    @override_settings(WORKER_TOKEN="browser")
    def test_edit_during_play(self):
        headers = {"Authorization": "Bearer browser", "X-Lease": str(uuid4())}

        def pulse(**data):
            return page.request.post(self.live_server_url + "/queue/play/poll/", data=data, headers=headers).json()

        for width in (1440, 360):
            page = self.session(width, "zh", "dark" if width == 1440 else "light", self.member)
            self.visit(page, "/play/")
            root = page.locator(".practice")
            board = page.locator(".board")
            stones = board.locator(".intersections use")
            pulse()
            page.click("#restart")
            expect(root).to_have_attribute("data-state", "human")
            page.click("#edit-board")
            expect(root).to_have_attribute("data-state", "editing")
            expect(page.locator("#seat-status")).to_have_text("已入席")
            board.press("Enter")
            board.press("ArrowRight")
            board.press("Enter")
            page.click("[data-side='1']")
            with page.expect_response("**/play/action/"):
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            expect(stones).to_have_count(2)
            expect(page.locator("[data-side='1']")).to_have_attribute("aria-pressed", "true")
            self.assertNotIn("moves", pulse(ready=True)["job"] or {})
            self.capture(page, f"play-edit-{width}")
            page.click("#apply-board")
            expect(root).to_have_attribute("data-state", "queued")
            job = pulse(ready=True)["job"]
            self.assertEqual(job["moves"], [[7, 7], [8, 7]])
            pulse(task=job, result={"point": [7, 8], "ms": 115, "report": {"winrate": 62}})
            expect(stones).to_have_count(3)
            page.click("#edit-board")
            expect(root).to_have_attribute("data-state", "editing")
            page.click("#clear-board")
            page.click("#confirm-play .primary")
            expect(stones).to_have_count(0)
            page.click("#restore-board")
            expect(stones).to_have_count(3)
            expect(page.locator(".log-rate")).to_have_text("62%")
            board.press("ArrowDown")
            board.press("Enter")
            expect(root).to_have_attribute("data-state", "queued")
            task = pulse(ready=True)["job"]
            pulse(task=task, progress={"winrate": 60})
            expect(root).to_have_attribute("data-state", "thinking")
            page.click("#edit-board")
            expect(root).to_have_attribute("data-state", "editing")
            pulse(task=task, result={"point": [8, 6], "ms": 240})
            expect(stones).to_have_count(4)
            page.click("#undo")
            board.press("ArrowDown")
            board.press("Enter")
            page.click("#apply-board")
            expect(root).to_have_attribute("data-state", "queued")
            self.assertEqual(pulse(ready=True)["job"]["moves"], [[7, 7], [8, 7], [7, 8], [8, 9]])
            page.click("#end-game")
            page.click("#confirm-play .primary")
            expect(root).to_have_attribute("data-state", "setup")
            page.context.close()
            self.assertFalse(self.errors)

    @override_settings(WORKER_TOKEN="browser")
    def test_play_login_and_tab_handoff(self):
        guest = self.session(390)
        self.visit(guest, "/")
        guest.click('.challenge[aria-label="挑战 Velvet"]')
        expect(guest.locator("h1")).to_have_text("登录后挑战引擎")
        self.assertIn("engine=" + str(self.other.engine_id), parse_qs(urlsplit(guest.url).query)["next"][0])
        guest.context.close()
        first = self.session(1440, "zh", "dark", self.member)
        headers = {"Authorization": "Bearer browser", "X-Lease": str(uuid4())}

        def pulse(**data):
            return first.request.post(self.live_server_url + "/queue/play/poll/", data=data, headers=headers).json()

        pulse()
        self.visit(first, "/play/")
        first.click("#restart")
        expect(first.locator(".practice")).to_have_attribute("data-state", "human")
        first.locator(".board").click()
        expect(first.locator(".practice")).to_have_attribute("data-state", "queued")
        job = pulse(ready=True)["job"]
        second = first.context.new_page()
        self.visit(second, "/play/")
        second.click("#restart")
        expect(second.locator("#restart")).to_contain_text("在此继续")
        self.assertEqual(len(pulse()["keep"]), 1)
        self.capture(second, "play-handoff")
        second.click("#restart")
        expect(second.locator(".practice")).to_have_attribute("data-state", "loading")
        pulse(task=job, result={"point": [3, 4], "ms": 10})
        expect(second.locator(".intersections use")).to_have_count(2)
        first.goto(self.live_server_url + "/")
        self.assertEqual(len(pulse()["keep"]), 1)
        second.click("#end-game")
        second.click("#confirm-play .primary")
        expect(second.locator(".practice")).to_have_attribute("data-state", "setup")
        self.assertEqual(pulse()["keep"], [])
        first.context.close()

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
        expect(page.locator("#broadcast-toggle")).to_have_text("展开")
        page.click("#broadcast-toggle")
        expect(page.locator("#broadcast-toggle")).to_have_text("收起")
        expect(page.locator(".broadcast:visible")).to_have_count(6)
        page.click("#broadcast-toggle")
        expect(page.locator(".broadcast:visible")).to_have_count(3)
        self.visit(page, "/studio/")
        self.assertIn("/login/", page.url)
        self.visit(page, "/guide/")
        expect(page.locator("#runtime .terms")).to_contain_text("未开启超线程")
        for button in page.locator("button[data-copy]").all():
            button.click()
            self.assertTrue(page.evaluate("window.copied.includes('/agent.txt')"))
            self.assertTrue(page.evaluate("window.copied.includes('按对战环境编译')"))
            self.assertFalse(page.evaluate("window.copied.includes('沙箱指令集')"))
        page.evaluate("() => {navigator.clipboard.writeText = async () => {throw Error()}}")
        page.click("#copy-prompt")
        expect(page.locator(".copy-help").first).to_be_visible()
        page.click("#validation summary")
        self.visit(page, "/rules/")
        for anchor in page.locator(".rule-menu nav a").all():
            anchor.click()
        for summary in page.locator("main summary").all():
            summary.click()
        self.assertFalse(self.errors)

    def test_live_results(self):
        def open_page(path, width):
            page = self.session(width)
            now = datetime.now(UTC)
            page.clock.install(time=now)
            page.clock.pause_at(now + timedelta(seconds=2))
            self.visit(page, path)
            return page

        ladder = open_page("/", 1440)
        ladder.fill("#ladder-search", "@stone-player")
        row = ladder.locator("#ranking tbody tr:visible")
        avatar = row.locator(".avatar").element_handle()
        games = open_page(self.active + "&page=2#history", 390)
        expect(games.locator(".matches tbody tr")).to_have_count(2)
        games.fill("[name=opponent]", "Vel")
        position = games.evaluate("scrollY")
        url = games.url
        chart = games.locator('[data-series="release-points"]')
        curve = games.locator('[data-series="game-points"]')
        expect(curve.locator("output")).to_contain_text("32 局")

        def settle_pair(index):
            try:
                opening = Opening.objects.order_by("id")[index]
                job = Job.objects.create(first=self.player, second=self.other, opening=opening)
                for black, result in [(self.player, "white"), (self.other, "black")]:
                    current = claim(1)
                    data = {"black": black.pk, "game": sample_game(opening.moves, result)}
                    self.assertEqual(settle(job.pk, str(current.lease), data), 200)
                self.player.engine.refresh_from_db()
                return str(round(self.player.engine.rating))
            finally:
                connections.close_all()

        # Keep synchronous database work off Playwright's event loop.
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        rating = pool.submit(settle_pair, 16).result()
        self.assertNotEqual(row.locator(".elo").inner_text(), rating)
        for page in (ladder, games):
            page.clock.fast_forward(1999)
        expect(games.locator(".matches tbody tr")).to_have_count(2)
        self.assertNotEqual(row.locator(".elo").inner_text(), rating)
        for page in (ladder, games):
            page.clock.fast_forward(1)

        expect(row.locator(".elo")).to_have_text(rating)
        expect(row.locator(".rank")).to_have_text("4")
        expect(row.locator(".rank")).to_have_attribute("data-direction", "down")
        self.assertGreater(ladder.locator('#ranking [data-direction="up"]').count(), 0)
        ladder.clock.fast_forward(3100)
        expect(ladder.locator("#ranking [data-direction]")).to_have_count(0)
        self.assertTrue(avatar.evaluate("node => node.isConnected"))
        expect(ladder.locator("#ladder-search")).to_be_focused()
        expect(chart.locator("output")).to_contain_text(rating)
        expect(curve.locator("output")).to_have_text(f"34 局 · {rating}")
        expect(games.locator(".target-row .elo")).to_have_text(rating)
        expect(games.locator(".nearby tbody .rank").first).to_have_text("1")
        expect(games.locator("#history summary")).to_contain_text("34")
        expect(games.locator(".matches tbody tr:visible")).to_have_count(4)
        expect(games.locator("[name=opponent]")).to_be_focused()
        expect(games.locator("[name=opponent]")).to_have_value("Vel")
        self.assertEqual(games.evaluate("scrollY"), position)
        self.assertEqual(games.url, url)

        curve.press("Home")
        svg = curve.locator("svg").element_handle()
        with games.expect_response(url.split("#")[0]) as unchanged:
            games.clock.fast_forward(2000)
        self.assertEqual(unchanged.value.status, 204)
        games.wait_for_function("!pending", polling=10)
        self.assertTrue(svg.evaluate("node => node.isConnected"))
        rating = pool.submit(settle_pair, 17).result()
        ladder.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(row.locator(".elo")).to_have_text(rating)
        games.route("**/games/?**", lambda route: route.abort(), times=1)
        with games.expect_event("requestfailed", predicate=lambda request: request.url == url.split("#")[0]):
            games.clock.fast_forward(2000)
        games.wait_for_function("!pending", polling=10)
        expect(games.locator(".game-filter-error")).to_be_empty()
        self.assertTrue(svg.evaluate("node => node.isConnected"))
        games.clock.fast_forward(2000)
        expect(games.locator(".target-row .elo")).to_have_text(rating)
        expect(curve).to_be_focused()
        expect(curve).to_have_attribute("aria-valuenow", "0")
        self.assertFalse(self.errors)

    def test_switch_player_keeps_position_after_detail_navigation(self):
        page = self.session(390)
        for offset in (0, 320, 880):
            self.visit(page, self.active + "&page=2#history")
            page.locator("input[name=q]").fill("Velvet")
            before = page.evaluate(
                """y => {
                window.scrollTo(0, y);
                document.querySelector("input[name=q]").form.requestSubmit();
                return scrollY;
            }""",
                offset,
            )
            expect(page.locator(".game-target h1")).to_have_text("Velvet")
            expect(page.locator("#history")).to_have_attribute("open", "")
            expect(page.locator("#history")).to_have_attribute("data-page", "2")
            self.assertEqual(page.evaluate("scrollY"), before)
            self.assertNotIn("#history", page.url)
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
            expect(page.locator(".estimates > span")).to_have_text("自评胜率" if lang == "zh" else "Own win %")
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
            page.locator(".comparison-modes a").nth(2).click()
            page.wait_for_load_state()
            expect(page.locator(".score-open")).to_have_count(0)
            page.locator(".comparison-modes a").nth(1).click()
            page.wait_for_load_state()
            expect(page.locator(".comparison-modes a").nth(1)).to_have_attribute("aria-current", "page")
            page.locator(".score-open").first.click()
            expect(page.locator("dialog")).to_be_visible()
            self.capture(page, f"{width}-evidence")
            page.keyboard.press("Escape")
            page.locator(".score-open").last.click()
            page.click("dialog button")
            page.locator(".comparison-modes a").first.click()
            page.wait_for_load_state()
            expect(page.locator(".comparison-modes a").first).to_have_attribute("aria-current", "page")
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
