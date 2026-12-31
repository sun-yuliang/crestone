import re
from unittest.mock import Mock, call

from django.test import TestCase

from worker.gomoku import move, opening_board, place

from .models import Opening
from .projects import GOMOKU


class CompetitionPagesTests(TestCase):
    def test_guide_links_short_localized_prompt_to_public_spec(self):
        for lang, label in [("zh", "复制基础提示词"), ("en", "Copy starter prompt")]:
            self.client.cookies["lang"] = lang
            page = self.client.get("/guide/", secure=True)
            self.assertContains(page, f'class="copy-inline" title="{label}"')
            self.assertContains(page, 'class="icon copy-check"', count=2)
            self.assertContains(page, "AI Agent")
            self.assertNotContains(page, "AI agent")
            prompt = re.search(r'<pre id="ai-prompt"[^>]*><code>(.*?)</code>', page.content.decode(), re.DOTALL)[1]
            self.assertLess(len(prompt), 450)
            body = page.content.decode()
            self.assertIn('id="copy-prompt" data-copy aria-controls="ai-prompt"', body)
            self.assertIn('data-copy aria-controls="improve-prompt"', body)
            improve = re.search(r'<pre id="improve-prompt"[^>]*><code>(.*?)</code>', body, re.DOTALL)[1]
            for example in (prompt, improve):
                self.assertIn(
                    "对战机 CPU 和沙箱指令集" if lang == "zh" else "match CPU and sandbox instruction set", example
                )
                self.assertNotIn("MESSAGE SAY", example)
                self.assertNotRegex(example, r"\d+ (?:句|手|comments|moves)")
            self.assertIn("重新提交" if lang == "zh" else "retry", prompt)
            self.assertIn("引擎链接" if lang == "zh" else "engine link", prompt)
            self.assertIn("自评胜率" if lang == "zh" else "win estimates", prompt)
            self.assertIn("观战趣味" if lang == "zh" else "fun to watch", prompt)
            self.assertIn("INFO max_memory", prompt)
            self.assertNotIn("128 MiB", prompt)
            self.assertIn("人机挑战" if lang == "zh" else "Human challenges", prompt)
            self.assertNotIn("与我共同" if lang == "zh" else "Work with me", improve)
            self.assertEqual(len(improve.splitlines()), 3)
            self.assertIn("天梯顶尖水平" if lang == "zh" else "top tier", improve)
            self.assertNotIn("提交新版本" if lang == "zh" else "submitting", improve)
            self.assertIn(f"https://testserver/tutorial/?lang={lang}&amp;format=text", improve)
            self.assertIn(f"https://testserver/agent.txt?project={GOMOKU}", improve)
            self.assertNotIn("/tutorial/", prompt)
            self.assertIn(f"https://testserver/agent.txt?project={GOMOKU}", prompt)
            self.assertIn("核心代码和算法" if lang == "zh" else "core code or algorithms", prompt)
            self.assertContains(page, "Allow automatic submissions" if lang == "en" else "允许此设备自动提交")
            self.assertNotContains(page, "核对码" if lang == "zh" else "matching code")
            self.assertContains(page, "Python 3.13.x")
            self.assertContains(page, "Gomocup Protocol")
            self.assertNotIn("CRESTONE_TOKEN", page.content.decode())
            self.assertIn("GitHub", page.content.decode())
            spec = self.client.get("/agent.txt", secure=True)
            self.assertTrue(spec["Content-Type"].startswith("text/plain"))
            for document in (page, spec):
                self.assertContains(document, "INFO max_memory 134217728")
                self.assertContains(document, "-O3 -DNDEBUG -march=x86-64")
                for term in ("WSL 2", "Zen 5c", "LTO", "AVX2", "AVX-512"):
                    self.assertContains(document, term)
                self.assertNotContains(document, "-march=native")
                self.assertNotContains(document, "znver5")
                self.assertNotContains(document, "-mavx")
                self.assertNotIn("zig", document.content.decode().lower())
                self.assertNotContains(document, "-O2")
            for term in (
                "BEGIN",
                "TURN 7,7",
                "BOARD",
                "DONE",
                "Linux x86-64",
                "SSE2",
                "256 MiB",
                "1 GiB",
                "g++",
                "GOARCH=amd64",
                "pbrain",
                "Pair on Crestone",
                "https://testserver/static/submit.py",
                "10 queued submissions",
                "paired device",
            ):
                self.assertContains(spec, term)
            self.assertEqual(self.client.get("/agent.txt?project=unknown").status_code, 404)

    def test_guide_sequence_copy_targets_and_shared_originality_policy(self):
        for lang, headings, warning in [
            (
                "zh",
                ["操作步骤", "给 AI Agent 的提示词", "对战环境", "提交与验证", "原创性要求"],
                "相似度过高可能被认定为抄袭。经核实违反原创性要求的引擎，平台有权将其移除或取消参赛资格。",
            ),
            (
                "en",
                [
                    "How to enter",
                    "Prompts for your AI Agent",
                    "Match environment",
                    "Submission and validation",
                    "Originality requirements",
                ],
                "Excessive similarity may be considered plagiarism.",
            ),
        ]:
            self.client.cookies["lang"] = lang
            guide = self.client.get("/guide/")
            html = guide.content.decode()
            offsets = [html.index(heading) for heading in headings]
            self.assertEqual(offsets, sorted(offsets))
            self.assertEqual(html[offsets[0] : offsets[1]].count("<li>"), 4)
            self.assertContains(guide, 'aria-controls="ai-prompt"', count=2)
            for url in ("/guide/", "/rules/", "/similarity/"):
                page = self.client.get(url)
                self.assertContains(page, '<strong class="originality-warning">' + warning)
                self.assertNotContains(page, "其他开源引擎")
                self.assertNotContains(page, "other open-source engines")
        spec = self.client.get("/agent.txt")
        self.assertContains(spec, "**Excessive similarity")
        self.assertContains(spec, "128 host tasks")
        self.assertNotContains(spec, "other open-source engines")

    def test_rules_navigation_and_language(self):
        for lang, heading in [("zh", "天梯积分"), ("en", "Ladder ratings")]:
            self.client.cookies["lang"] = lang
            page = self.client.get("/rules/")
            self.assertContains(page, f'href="/rules/?project={GOMOKU}" aria-current="page"')
            self.assertContains(page, f"<h2>{heading}</h2>")
            self.assertContains(page, f'href="/guide/?project={GOMOKU}"')
            for chapter in ("gomoku", "protocol", "matches", "rating"):
                self.assertContains(page, f'href="#{chapter}"')
                self.assertContains(page, f'<section id="{chapter}">')
        for path in ("/guide/", "/rules/"):
            self.assertEqual(self.client.get(path + "?project=unknown").status_code, 404)

    def test_reserve_diagram_is_separate_from_validation_and_the_ladder(self):
        for lang, caption, explanation in (
            ("zh", "仅作演示，不用于天梯对局。", "为什么常从边上开局？"),
            ("en", "For illustration only. Not used on the ladder.", "Why start near an edge?"),
        ):
            self.client.cookies["lang"] = lang
            page = self.client.get("/rules/")
            self.assertContains(page, caption)
            heading = "开局示例 · 轮到白方" if lang == "zh" else "Sample opening · White to play"
            self.assertContains(page, f"<strong>{heading}</strong>")
            self.assertContains(page, explanation)
            self.assertContains(page, "M12 · J12 · L13 · M13 · I14")
            for n, square in enumerate(("M12", "J12", "L13", "M13", "I14"), 1):
                self.assertContains(page, f"<title>{n} · {square}</title>")
            self.assertEqual(len(opening_board(page.context["sample"])), 5)
            self.assertEqual(page.context["opening_count"], 0)
            self.assertEqual(page.context["game_limit"], 0)
        self.assertFalse(Opening.objects.exists())

    def test_rules_explain_move_order_clocks_and_scoring_in_both_languages(self):
        for lang, phrases in (
            (
                "zh",
                (
                    "黑方先走，白方后走",
                    "黑方（先手）",
                    "第 6 手由白方下",
                    "每方整局共用 60 秒",
                    "换色两局都通过复核",
                    "1 胜 1 和的胜率是 75%",
                    "先从还有可用对手的引擎中抽一台",
                    "不足 20 组的引擎共享定级加成",
                    "最多占抽签总权重的一半",
                    "可选对手的数量不影响这次抽签",
                    "达到 100、200、300 分时依次降到 3、2、1",
                    "从 400 分起权重为 0.5",
                    "安排满 20 组后恢复常规抽签",
                    "隐藏分就不会低于继承值",
                    "首次参赛时，隐藏分从 1500 分起步",
                    "首轮配对沿用上一版最后的隐藏分",
                    "每个版本的公开 Elo 都从 1500 分起步",
                    "隐藏分不计入公开 Elo",
                    "1660 和 1340",
                ),
            ),
            (
                "en",
                (
                    "Black plays move 1, White plays move 2",
                    "White plays move 6",
                    "60 seconds for the entire game",
                    "verified two-game pairs",
                    "One win and one draw give 75%",
                    "first draws an engine",
                    "fewer than 20 assignments",
                    "at most half the total draw weight",
                    "drops to 3, 2 and 1",
                    "At 400 points it drops to 0.5",
                    "Regular draws resume after 20 assignments",
                    "keeps at least its inherited estimate",
                    "An engine’s first release starts with a private estimate of 1500",
                    "The first pairing after an update uses the previous release’s final private estimate",
                    "Each release starts with a public Elo of 1500",
                    "Private estimates never enter public Elo",
                    "1660 and 1340",
                ),
            ),
        ):
            self.client.cookies["lang"] = lang
            page = self.client.get("/rules/")
            for phrase in phrases:
                self.assertContains(page, phrase)

    def test_protocol_example_matches_the_referee(self):
        # Replay the documented white turns against the real command generator.
        page = self.client.get("/rules/")
        lines = re.findall(r"<span>[^<]+</span><code>([^<]+)</code>", page.content.decode())
        start, ok, first, reply, second, follow_up = lines
        opening = ((9, 13), (10, 12), (10, 13))
        self.assertContains(page, "验证用的三子局面 J2、K3、K2")
        self.assertContains(self.client.get("/agent.txt"), "BOARD\n9,13,2\n10,12,1\n10,13,2\nDONE")
        board = opening_board(opening)
        white = Mock(ms=20)
        white.ask.side_effect = [ok, reply, follow_up]
        self.assertFalse(place(board, move(white, board, 1, True), 1))
        self.assertFalse(place(board, (11, 13), 0))
        white.ms = 380
        self.assertFalse(place(board, move(white, board, 1, False), 1))
        self.assertEqual(
            white.ask.call_args_list, [call(start), call(first, report=None), call(second, report=None)]
        )
