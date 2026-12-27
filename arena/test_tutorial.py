import re

from django.test import SimpleTestCase

from worker.gomoku import SIZE, place

from .projects import GOMOKU
from .templatetags.ui import point_name
from .tutorial import tutorial_material


def point(label):
    return ord(label[0]) - ord("A"), SIZE - int(label[1:])


def winners(board, color):
    return {
        move
        for x in range(SIZE)
        for y in range(SIZE)
        if (move := (x, y)) not in board and place(board.copy(), move, color)
    }


class TutorialTests(SimpleTestCase):
    def test_bilingual_navigation_matches_headings_without_prompts(self):
        for lang, title in (("zh", "教程"), ("en", "Tutorial")):
            self.client.cookies["lang"] = lang
            page = self.client.get("/tutorial/", secure=True)
            self.assertContains(page, f"<h1>{title}</h1>")
            self.assertContains(page, f'href="/tutorial/?project={GOMOKU}" aria-current="page"')
            html = page.content.decode()
            nav = html.split('<nav class="primary-nav"', 1)[1].split("</nav>", 1)[0]
            self.assertLess(nav.index('href="/rules/'), nav.index('href="/tutorial/'))
            self.assertLess(nav.index('href="/similarity/'), nav.index('href="/rules/'))
            self.assertNotIn("prompt", html.lower())
            self.assertNotIn("提示词", html)
            chapters = tutorial_material(lang == "en")["chapters"]
            self.assertEqual([k for k, _ in chapters][2:5], ["search", "threats", "monte-carlo"])
            self.assertEqual(re.findall(r'<a href="#([^"]+)"><span>0\d</span>(.*?)</a>', html), chapters)
            self.assertEqual(re.findall(r'<section id="([^"]+)">\s*<h2>(.*?)</h2>', html), chapters)
            self.assertContains(page, 'encoding="application/x-tex"', count=2)
        self.assertEqual(self.client.get("/tutorial/?project=unknown").status_code, 404)

    def test_text_includes_collapsed_material_and_original_links_without_scripts(self):
        for lang, title in (("zh", "跨棋类资料库"), ("en", "Reading across games")):
            self.client.cookies["lang"] = "en" if lang == "zh" else "zh"
            page = self.client.get("/tutorial/", {"lang": lang, "format": "text"})
            self.assertEqual(page["Content-Type"], "text/plain; charset=utf-8")
            self.assertContains(page, title)
            self.assertContains(page, "## ", count=9)
            for term in ("<script", "<svg", "data-demo", "github.com/login", "aria-controls", "&amp;"):
                self.assertNotContains(page, term)
            for term in (
                "α ≥ β",
                "PUCT",
                "NNUE",
                "https://arxiv.org/abs/2503.13178",
                "fs15x",
                r"\frac{\sqrt{N}}{1+n}",
                "TT",
                "LMR",
                "PVS",
                "VCF",
                "VCT",
                "0.5375",
            ):
                self.assertContains(page, term)
            self.assertIn("futility pruning", page.content.decode().lower())
            material = tutorial_material(lang == "en")
            for line in material["lines"]:
                self.assertNotContains(page, " ".join(line))
            for term in ("LMP", "Cresto", "log₁₀", "AI Agent", "核对原图", "先把棋盘看全", "先试蒸馏"):
                self.assertNotContains(page, term)
            for name, *_, url in material["engines"]:
                self.assertContains(page, name)
                self.assertContains(page, url)

    def test_shared_replay_boards_and_concise_lessons(self):
        material = tutorial_material(False)
        page = self.client.get("/tutorial/?lang=zh")
        html = page.content.decode()
        self.assertContains(page, "四三胜")
        self.assertContains(page, "预算有限时，可考虑蒸馏")
        self.assertContains(page, 'class="board"', count=3)
        self.assertNotContains(page, "pair-lab")
        ids = re.findall(r' id="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)))
        for prefix in ("puzzle-", "main-", "variation-"):
            for paint in ("ink", "ivory", "shadow"):
                self.assertIn(prefix + paint, ids)
                self.assertIn(f"url(#{prefix}{paint})", html)
        body = html.split("<article>")[1].split('id="engines"')[0]
        self.assertNotIn("Cresto", body)
        self.assertNotRegex(body.split('id="routes"')[1], r"F9|F10")
        for points, line in zip(material["game_points"], material["lines"], strict=True):
            self.assertEqual(list(map(point_name, points)), line)

    def test_comparison_uses_one_freestyle_league_in_rank_order(self):
        engines = tutorial_material(False)["engines"]
        self.assertEqual(
            [(name, rank) for name, _, rank, *_ in engines],
            [
                ("Rapfi", 1),
                ("KataGomo", 2),
                ("AlphaGomoku · MK", 3),
                ("PentaZen", 8),
                ("SlowRenju", 13),
            ],
        )
        self.assertEqual([row[3] for row in engines], [2495, 2290, 2190, 1556, 1195])
        html = self.client.get("/tutorial/").content.decode().split('id="engines"')[1].split('id="reading"')[0]
        self.assertIn('<p><a href="https://gomocup.org/">Gomocup</a>', html)
        self.assertEqual(html.count("<table"), 1)
        self.assertIn("2026_f20_1.html", html)
        self.assertNotIn("<details", html)
        self.assertEqual(re.findall('<a href="(https://github.com/[^"]+)"', html), [row[-1] for row in engines])

    def test_intro_and_forced_replies_with_the_referee(self):
        material = tutorial_material(False)
        visible = {point_name((x, y)) for x in range(SIZE) for y in range(SIZE)}
        puzzle = material["puzzle"]
        board = {}
        self.assertEqual(len(puzzle["black"]), len(puzzle["white"]))
        for color, side in enumerate(("black", "white")):
            for label in puzzle[side]:
                self.assertIn(label, visible)
                self.assertFalse(place(board, point(label), color))
        line = puzzle["line"]
        labels = list(map(point_name, material["puzzle_points"]))
        self.assertEqual(labels[: -len(line) : 2], puzzle["black"])
        self.assertEqual(labels[1 : -len(line) : 2], puzzle["white"])
        self.assertEqual(labels[-len(line) :], line)
        self.assertIn(line[0], puzzle["choices"])
        self.assertTrue(set(puzzle["choices"]).issubset(line))
        self.assertEqual(len(puzzle["notes"]), len(line) + 1)
        for label in puzzle["choices"]:
            self.assertIn(label, visible)
            self.assertNotIn(point(label), board)
        for ply, move in enumerate(line):
            self.assertIn(move, visible)
            won = place(board, point(move), ply % 2)
            self.assertEqual(won, ply == len(line) - 1)
            if ply in (0, 2):
                self.assertFalse(winners(board, 1))
                expected = ["J8"] if ply == 0 else ["H5", "H10"]
                self.assertEqual(winners(board, 0), set(map(point, expected)))

    def test_published_lines_and_forcing_moves_with_the_referee(self):
        main, other = tutorial_material(False)["lines"]
        self.assertEqual((len(main), len(other)), (39, 37))
        self.assertEqual(main[:21], other[:21])
        self.assertEqual((main[19], main[20], main[21], other[21]), ("E5", "I9", "F9", "J9"))
        for line, counter in ((main, 22), (other, 30)):
            board = {}
            for ply, label in enumerate(line, 1):
                move = point(label)
                self.assertNotIn(move, board)
                self.assertEqual(place(board, move, (ply - 1) % 2), ply == len(line))
                if ply == counter:
                    self.assertEqual(winners(board, 1), {point(line[ply])})
                if 23 <= ply < len(line) and ply % 2 and not (line is other and ply == 29):
                    self.assertFalse(winners(board, 1))
                    targets = line[ply:] if ply == len(line) - 2 else line[ply : ply + 1]
                    self.assertEqual(winners(board, 0), set(map(point, targets)))
