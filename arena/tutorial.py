"""Reading notes and worked examples for the algorithm tutorial."""

from html.parser import HTMLParser
from urllib.parse import urljoin

from worker.gomoku import SIZE


class TutorialText(HTMLParser):
    """Render the article and its primary links without navigation or interactive controls."""

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.parts = []
        self.article = False
        self.skip = 0
        self.pre = False

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.article = True
        if not self.article:
            return
        attrs = dict(attrs)
        if not self.skip and tag == "math":
            self.parts.append(attrs["alttext"])
        if self.skip or tag in ("script", "svg", "button", "math") or "data-demo" in attrs:
            if tag not in ("input", "br", "hr"):
                self.skip += 1
            return
        if tag == "a":
            self.href = urljoin(self.base, attrs["href"])
        if tag in ("p", "tr", "br", "li", "summary", "pre", "h3", "div"):
            self.parts.append("\n")
        if tag == "h2":
            self.parts.append("\n\n## ")
        if tag == "pre":
            self.pre = True

    def handle_endtag(self, tag):
        if tag == "article":
            self.article = False
        if not self.article:
            return
        if self.skip:
            self.skip -= 1
        elif tag == "a":
            self.parts.append(f" <{self.href}> ")
        elif tag in ("th", "td", "span", "strong", "b", "code", "small"):
            self.parts.append(" ")
        elif tag == "pre":
            self.pre = False

    def handle_data(self, data):
        if self.article and not self.skip:
            self.parts.append(data if self.pre else data.replace("\n", " "))

    def extract(self, html):
        self.feed(html)
        self.close()
        lines = "".join(self.parts).splitlines()
        return "\n".join(line.rstrip() for line in lines if line.strip()) + "\n"


def board_points(labels):
    return [(ord(label[0]) - ord("A"), SIZE - int(label[1:])) for label in labels]


def tutorial_material(en):
    def t(zh, english):
        return english if en else zh

    chapters = [
        ("tactics", t("从一手棋到一盘棋", "From one move to a game")),
        ("routes", t("两种办法决定下一手", "Two ways to choose a move")),
        ("search", t("Alpha-Beta：搜索与剪枝", "Alpha-beta search and pruning")),
        ("threats", t("VCF 与 VCT：专项搜索", "VCF and VCT solvers")),
        ("monte-carlo", t("MCTS：下一次搜索分给哪一手", "MCTS and the next visit")),
        ("training", t("评估与训练", "Evaluation and training")),
        ("practice", t("开发与验证", "Development and testing")),
        ("engines", t("向顶尖引擎学习", "Learn from top engines")),
        ("reading", t("跨棋类资料库", "Reading across games")),
    ]
    # Transcribed from the three numbered boards in Gomoku / Example game.
    opening = "H8 G8 G7 F7 H7 F6 G6 F8 F5 I8 I7 J7 H9 H6 G9 J6 G5 G4 H5 E5 I9"
    continuations = [
        "F9 F10 E11 H10 H11 J10 K11 I10 G10 L10 K10 K9 J9 J8 M11 K7 G11 L6",
        "J9 J10 K11 H10 H11 F10 E11 G11 J8 J5 I5 E9 F9 D8 C7 H12",
    ]
    lines = [(opening + " " + tail).split() for tail in continuations]
    puzzle = {
        "title": t("黑棋怎样走出四三胜？", "How can Black make a four and a three?"),
        "black": ["F8", "G8", "I8", "H6", "H7"],
        "white": ["E8", "E6", "F10", "J7", "K9"],
        "choices": ["H8", "H9", "J8"],
        "line": ["H8", "J8", "H9", "H10", "H5"],
        "notes": [
            t("点一个标记，让黑棋同时形成冲四和活三。", "Pick a point that makes a closed four and an open three."),
            t("黑 H8 横向冲四，纵向成活三。这就是四三。", "H8 makes a closed four across and an open three down."),
            t("白 J8 挡住横线，黑棋还有纵向的活三。", "White must block at J8. The vertical three stays open."),
            t("黑 H9 做成活四，H5 和 H10 都能赢。", "H9 makes an open four. Both H5 and H10 win."),
            t("白挡 H10。若挡 H5，黑就下 H10。", "White blocks H10. Blocking H5 would leave H10 open."),
            t("黑 H5 连五，四三取胜。", "H5 completes five for Black."),
        ],
        "hint": t("找第 8 行和 H 列的交点。", "Look where row 8 meets the H file."),
    }
    setup = [move for pair in zip(puzzle["black"], puzzle["white"], strict=True) for move in pair]
    # All five entries appear in the same 2026 freestyle final.
    engines = [
        ("Rapfi", "αβ / MCTS · NNUE", 1, 2495, "https://github.com/dotb1ue/rapfi"),
        ("KataGomo", "MCTS · VCF", 2, 2290, "https://github.com/hzyhhzy/KataGomo/tree/Gom2026"),
        ("AlphaGomoku · MK", "MCGS · VCF", 3, 2190, "https://github.com/MaciejKozarzewski/AlphaGomoku"),
        ("PentaZen", "PVS · VCF", 8, 1556, "https://github.com/sun-yuliang/pentazen"),
        ("SlowRenju", "αβ · TT · VCF", 13, 1195, "https://github.com/wind23/SlowRenju"),
    ]
    return {
        "chapters": chapters,
        "titles": {key.replace("-", "_"): title for key, title in chapters},
        "puzzle": puzzle,
        "puzzle_points": board_points(setup + puzzle["line"]),
        "lines": lines,
        "game_points": [board_points(line) for line in lines],
        "engines": engines,
    }
