"""Check complete game playback against a virtual clock with Playwright and local Chrome."""

import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import django
from django.template import Context, Template
from playwright.sync_api import sync_playwright

ARENA = Path(__file__).resolve().parents[1] / "arena"
sys.path.insert(0, str(ARENA.parent))
os.environ.update(CRESTONE_DEV="1", DJANGO_SETTINGS_MODULE="arena.settings")
django.setup()
TEMPLATE = (ARENA / "templates/ladder.html").read_text(encoding="utf-8")
CARD = re.search(r'<template id="broadcast-card">.*?</template>', TEMPLATE, re.DOTALL)[0]
CARD = Template(CARD).render(Context({"en": False}))
LINE = [[i // 2, 7 + i % 2] for i in range(9)]
# Two rows of each checkerboard phase give a full board without a five.
CELLS = [[x, y] for y in range(15) for x in range(15)]
BLACK = [p for p in CELLS if (p[0] + p[1] // 2) % 2 == 0]
WHITE = [p for p in CELLS if p not in BLACK]
FULL = [point for pair in zip(BLACK, WHITE, strict=False) for point in pair] + BLACK[len(WHITE) :]


def game(key, *, draw=False, times=None, preferred=False):
    line = FULL if draw else LINE
    delays = times if times is not None else [0] * (len(line) - 3)
    return {
        "id": str(key),
        "black": "A",
        "white": "B",
        "preferred": preferred,
        "opening": line[:3],
        "moves": [[x, y, ms] for (x, y), ms in zip(line[3:], delays, strict=True)],
        "winner": "draw" if draw else "black",
        "reason": "full" if draw else "five",
        "fault_ms": 0,
    }


def start(browser, *games):
    page = browser.new_page(reduced_motion="no-preference")
    initial = json.dumps({"games": games, "cursor": "initial"})
    page.set_content(f"""
        <main id="broadcast" data-url="http://localhost/broadcasts/">
          <button id="broadcast-toggle" hidden><span></span></button>
          <button class="speech-switch" hidden></button>
          <input type="checkbox" id="broadcast-mine">
          <div class="broadcasts"></div><div id="broadcast-status"></div>{CARD}
        </main>
        <script id="initial-broadcast" type="application/json">{initial}</script>
        <script>
          const en = false, requests = [];
          let next;
          function hide(hidden) {{
            Object.defineProperty(document, "hidden", {{value: hidden, configurable: true}});
            document.dispatchEvent(new Event("visibilitychange"));
          }}
          window.fetch = async (url, options) => {{
            requests.push([url.searchParams.getAll("known"), options.credentials]);
            if (!next) throw Error();
            return {{ok: true, json: async () => next}};
          }};
        </script>""")
    page.add_style_tag(path=ARENA / "static/base.css")
    page.add_style_tag(path=ARENA / "static/site.css")
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    page.clock.install(time=epoch)
    page.clock.pause_at(epoch + timedelta(seconds=1))
    page.add_script_tag(path=ARENA / "static/board.js")
    page.add_script_tag(path=ARENA / "static/voices.js")
    page.add_script_tag(path=ARENA / "static/broadcast.js")
    return page


def record(page, key):
    page.evaluate(
        """id => {
        const grid = document.querySelector('[data-id="' + id + '"] .intersections');
        window.steps = [];
        new MutationObserver(() => steps.push([grid.childElementCount, performance.now()]))
            .observe(grid, {childList: true});
    }""",
        str(key),
    )


def check_messages(browser):
    reports = {
        "4": {"winrate": 0, "say": "First"},
        "5": {"winrate": 87, "say": "你上当了。"},
        "6": {"winrate": 63, "say": "Skipped"},
        "7": {"winrate": 100, "say": "Skipped"},
        "8": {"say": "Later"},
    }
    page = start(browser, dict(game(1, times=[50, 50, 50, 50, 3300, 50]), reports=reports))
    bubbles = page.locator(".remarks span")
    rates = page.locator(".estimates strong")

    def positions():
        return page.locator(".rivals, .rivals .stone, .estimates strong, .board").evaluate_all(
            "nodes => nodes.map(node => node.getBoundingClientRect().top)"
        )

    initial = positions()
    assert page.locator(".estimates > span").inner_text() == "自评"
    assert page.locator(".estimates").get_attribute("title") == "引擎自己估计的获胜概率"
    assert rates.all_text_contents() == ["—", "—"]
    page.clock.run_for(90)
    assert rates.all_text_contents() == ["—", "0%"]
    page.clock.run_for(250)
    assert rates.all_text_contents() == ["100%", "63%"]
    assert bubbles.all_text_contents() == ["你上当了。", "First"]
    assert positions() == initial
    page.evaluate("hide(true)")
    page.clock.run_for(5000)
    page.evaluate("hide(false)")
    page.clock.run_for(2600)
    assert bubbles.all_text_contents() == ["你上当了。", "First"]
    page.clock.run_for(300)
    assert bubbles.all_text_contents() == ["", ""]
    assert positions() == initial
    page.clock.run_for(450)
    assert bubbles.all_text_contents() == ["", "Later"]
    page.locator(".speech-switch").evaluate("el => el.click()")
    assert bubbles.all_text_contents() == ["", ""]
    assert rates.all_text_contents() == ["100%", "63%"]
    page.evaluate("data => { next = data }", {"games": [game(2)]})
    page.clock.run_for(6000)
    assert page.locator(".broadcast").get_attribute("data-id") == "2"
    assert page.locator(".estimates").is_hidden()
    assert rates.all_text_contents() == ["—", "—"]
    page.close()


def check_rotation(browser):
    page = start(browser, game(1, draw=True), game(2, draw=True), game(3), game(4), game(5), game(6))
    page.evaluate("window.first = document.querySelector('.broadcast')")
    # None of the six original games survive the next server snapshot.
    page.evaluate("data => { next = data }", {"games": [game(i) for i in range(99, 93, -1)]})
    short = page.locator('[data-id="3"]')
    assert short.locator(".intersections use").count() == 3
    page.clock.run_for(275)
    assert short.locator(".intersections use").count() == 8
    assert short.locator(".move-label").text_content() == "第 8 手 · D7"
    assert short.locator(".turn-label").text_content() == "黑方走棋"
    assert not short.get_attribute("data-winner") and not short.locator("line").count()
    page.clock.run_for(50)
    assert short.get_attribute("data-winner") == "black" and short.locator("line").count() == 1
    page.clock.run_for(2800)
    assert not page.evaluate("requests")
    page.clock.run_for(350)
    assert page.evaluate("requests") == [[list("123456"), "omit"]]
    assert page.locator(".broadcast").evaluate_all("cards => cards.map(c => c.dataset.id)") == [
        "1",
        "2",
        "99",
        "4",
        "5",
        "6",
    ]
    assert not page.locator('[data-id="99"] line').count()
    assert page.evaluate("document.querySelector('.broadcast') === first")
    assert page.locator('[data-id="1"] .intersections use').count() > 20
    assert page.locator(".broadcast:visible").count() == 3
    assert page.locator('[data-id="4"] .intersections use').count() == 3
    toggle = page.locator("#broadcast-toggle")
    toggle.evaluate("el => el.click()")
    assert toggle.get_attribute("aria-expanded") == "true"
    assert page.locator(".broadcast:visible").count() == 6
    assert page.evaluate("document.querySelector('.broadcast') === first")
    toggle.evaluate("el => el.click()")
    assert page.locator(".broadcast:visible").count() == 3
    page.close()


def check_player_names(browser):
    reports = {"4": {"winrate": 100, "say": "轮到你了"}, "5": {"winrate": 0}}
    page = start(
        browser,
        dict(game(1), black="Velvet", white="Strata", black_version="v1", white_version="v2", reports=reports),
        dict(game(2), black="W" * 32, white="长名字" * 10, reports=reports),
        dict(game(3), black="cresto-medium", white="A" * 32),
    )
    page.clock.run_for(150)
    page.evaluate("document.querySelector('main').classList.add('wrap')")
    assert page.locator(".rivals small:visible, .broadcast-meta .estimates").count() == 0
    assert page.locator(".rivals .estimates:visible").count() == 2
    assert page.locator(".rivals b").first.get_attribute("title") == "Velvet"
    for width in (320, 360, 768, 920, 1024, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        page.clock.run_for(50)
        page.wait_for_function(
            """() => [...document.querySelectorAll('.broadcast')].every(card => {
            const row = card.querySelector('.rivals').getBoundingClientRect();
            const [black, white] = [...card.querySelectorAll('.rivals b')].map(el => el.getBoundingClientRect());
            const rates = card.querySelector('.estimates').getBoundingClientRect();
            if (row.height !== 36 || black.top !== white.top || black.right > white.left) return false;
            if (rates.width && (black.right > rates.left || white.left < rates.right ||
                Math.abs(rates.left + rates.right - row.left - row.right) > 1)) return false;
            return [...card.querySelectorAll('.rivals b')].every(name =>
                name.scrollWidth <= name.clientWidth + 1 || name.parentElement.dataset.full === name.textContent);
        })""",
            polling=20,
            timeout=2000,
        )
        assert not page.locator('[data-id="1"] [data-full]').count(), width
    long_name = page.locator('[data-id="2"] .rivals b').first
    long_name.focus()
    assert long_name.evaluate(
        """el => getComputedStyle(el.parentElement, '::after').content.includes(el.textContent)"""
    )
    page.close()


def check_board_geometry(browser):
    page = start(browser, game(1), game(2), game(3))
    page.clock.run_for(350)
    for width in (320, 768, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.locator(".board").evaluate_all("""boards => boards.every(svg => {
            const equal = (a, b) => Math.abs(a - b) < 0.01;
            const box = svg.getBoundingClientRect();
            const grid = svg.querySelector(".grid rect").getBoundingClientRect();
            if (!equal(box.width, box.height) || !equal(grid.width, grid.height)) return false;
            const aligned = (el, x, y) => {
                const rect = el.getBoundingClientRect();
                return equal(rect.x + rect.width / 2, grid.x + x * grid.width / 14) &&
                    equal(rect.y + rect.height / 2, grid.y + y * grid.height / 14);
            };
            const stars = [...svg.querySelectorAll(".grid circle")];
            const last = svg.querySelector(".intersections use:last-child");
            return stars.length === 5 && stars.every(star => aligned(star, star.cx.baseVal.value, star.cy.baseVal.value))
                && aligned(svg.querySelector(".last-mark"), last.x.baseVal.value, last.y.baseVal.value);
        })""")
    page.close()


def check_staggered_results(browser):
    # One board has just won when its neighbor's hold expires.
    page = start(
        browser, game(1), game(2, times=[2800, 50, 50, 50, 50, 50]), game(3, draw=True), game(4), game(5), game(6)
    )
    page.evaluate("data => { next = data }", {"games": [game(i) for i in range(7, 13)]})
    page.clock.run_for(3299)
    assert not page.evaluate("requests")
    page.clock.run_for(100)
    second = page.locator(".broadcast").nth(1)
    assert page.locator(".broadcast").first.get_attribute("data-id") == "7"
    assert second.get_attribute("data-id") == "2" and second.get_attribute("data-winner") == "black"
    page.evaluate("hide(true)")
    page.clock.run_for(20000)
    page.evaluate("hide(false)")
    page.clock.run_for(2500)
    assert second.get_attribute("data-id") == "2"
    assert 50 < page.locator('[data-id="3"] use').count() < 135
    page.clock.run_for(700)
    assert second.get_attribute("data-id") == "8"
    assert page.locator('[data-id="3"] use').count() < 150
    page.close()


def check_slow_filter(browser):
    page = start(browser, game(1, draw=True), *(game(i) for i in range(2, 7)))
    page.evaluate("""() => {
        window.cards = [...document.querySelectorAll(".broadcast")];
        window.fetch = () => new Promise(resolve => {
            window.complete = data => resolve({ok: true, json: async () => data});
        });
    }""")
    toggle = page.locator("#broadcast-mine")
    toggle.evaluate("el => el.click()")
    page.clock.run_for(1200)
    assert page.locator(".broadcast").count() == 6
    assert page.locator("#broadcast-status").is_hidden()
    assert page.locator('[data-id="1"] use').count() > 20
    page.evaluate(
        "data => complete(data)", {"active": "9", "games": [game(1, draw=True), *map(game, range(7, 12))]}
    )
    assert page.evaluate("cards.every((card, i) => card === document.querySelectorAll('.broadcast')[i])")
    assert page.locator('[data-id="1"] use').count() > 20
    assert page.locator(".broadcast").nth(1).get_attribute("data-id") == "7"
    toggle.evaluate("el => el.click()")
    page.evaluate("window.stale = complete")
    toggle.evaluate("el => el.click()")
    page.evaluate("stale({games: []})")
    assert page.locator(".broadcast").count() == 6
    page.close()


def check_filter(browser):
    page = start(browser, game(1), game(2))
    page.evaluate("data => { next = data }", {"games": [], "active": None})
    toggle = page.locator("#broadcast-mine")
    toggle.evaluate("el => el.click()")
    assert page.evaluate("requests.at(-1)") == [[], "same-origin"]
    assert page.locator(".broadcast").count() == 0
    assert "暂无对局" in page.locator("#broadcast-status").text_content()
    sample = {**game(4), "black_version": "v3", "white_version": "v2"}
    page.evaluate("data => { next = data }", {"games": [sample], "active": "9"})
    page.clock.run_for(3100)
    assert page.locator(".rivals small").all_text_contents() == ["", ""]
    page.evaluate("data => { next = data }", {"games": [game(1), game(2)]})
    toggle.evaluate("el => el.click()")
    assert page.evaluate("requests.at(-1)") == [[], "omit"]
    assert page.locator(".broadcast").count() == 2
    page.close()


def check_timing(browser):
    page = start(browser, game(1, times=[0, 49, 50, 51, 250, 5000]))
    record(page, 1)
    started = page.evaluate("performance.now()")
    page.clock.run_for(5400)
    assert not page.locator(".broadcast").get_attribute("data-winner")
    page.clock.run_for(200)
    assert page.locator(".broadcast").get_attribute("data-winner") == "black"
    steps = page.evaluate("steps")
    assert [n for n, _ in steps] == list(range(4, 10))
    # Each absolute deadline may be rounded to the next 16 ms frame, once.
    for (_, at), offset in zip(steps, [50, 100, 150, 201, 451, 5451], strict=True):
        assert 0 <= at - started - offset <= 16
    assert page.evaluate("document.getAnimations().length") == 0
    page.close()


def check_offline_draw(browser):
    page = start(browser, game(1, draw=True))
    record(page, 1)
    started = page.evaluate("performance.now()")
    # Missing cards cannot be filled offline. The existing game plays to the end.
    page.clock.run_for(15000)
    assert page.evaluate("requests.length") > 0
    assert page.locator(".turn-label").text_content() == "和棋"
    assert page.locator(".broadcast-meta .stone").is_hidden()
    steps = page.evaluate("steps")
    assert [n for n, _ in steps] == list(range(4, 226))
    assert all(0 <= at - started - (n - 3) * 50 <= 16 for n, at in steps)
    page.evaluate("next = {games: [], cursor: 'initial'}")
    page.clock.run_for(9000)
    assert page.locator(".intersections use").count() == 225
    assert page.locator(".broadcast").get_attribute("data-id") == "1"
    page.close()


def check_stalled_frame(browser):
    page = start(browser, game(1, draw=True))
    record(page, 1)
    page.clock.run_for(1000)
    page.clock.fast_forward(145)
    assert len(page.evaluate("steps")) == 21
    page.clock.run_for(1000)
    steps = page.evaluate("steps")
    assert [n for n, _ in steps] == list(range(4, 4 + len(steps)))
    assert len(steps) >= 40
    resumed = steps[20][1]
    for i, (_, at) in enumerate(steps[21:], 1):
        assert 0 <= at - resumed - i * 50 <= 16
    page.close()


def check_empty_and_resume(browser):
    page = start(browser)
    timeout = {**game(7), "moves": [], "winner": "black", "reason": "timeout", "fault_ms": 60000}
    page.evaluate("data => { next = data }", {"games": [timeout], "cursor": "after-timeout"})
    page.clock.run_for(3100)
    page.evaluate("next = {games: [], cursor: 'after-timeout'}")
    assert page.locator(".intersections use").count() == 3
    assert not page.locator(".broadcast").get_attribute("data-winner")
    page.clock.run_for(59800)
    assert not page.locator(".broadcast").get_attribute("data-winner")
    page.clock.run_for(200)
    assert page.locator(".turn-label").text_content() == "黑方获胜"
    assert not page.locator("line").count()
    calls = page.evaluate("requests.length")
    page.evaluate("hide(true)")
    page.clock.run_for(60000)
    assert page.evaluate("requests.length") == calls
    page.evaluate("data => { next = data }", {"games": [game(50), {"id": "7"}], "cursor": "now"})
    page.evaluate("hide(false)")
    # The next game can fill an empty slot but cannot displace the paused result.
    assert page.evaluate("requests.at(-1)") == [["7"], "omit"]
    assert page.locator(".broadcast").first.get_attribute("data-id") == "7"
    assert page.locator(".broadcast").nth(1).get_attribute("data-id") == "50"
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome" if os.name == "nt" else None)
        check_messages(chrome)
        check_rotation(chrome)
        check_player_names(chrome)
        check_board_geometry(chrome)
        check_staggered_results(chrome)
        check_slow_filter(chrome)
        check_filter(chrome)
        check_timing(chrome)
        check_offline_draw(chrome)
        check_stalled_frame(chrome)
        check_empty_and_resume(chrome)
        chrome.close()
        print("Broadcast playback checks passed.")
