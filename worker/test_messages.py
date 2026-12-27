import os
import sys
import time
from unittest import TestCase, skipUnless
from unittest.mock import call, patch

from .gomoku import Fault
from .messages import collect, speech
from .sandbox import Brain


class MessageTests(TestCase):
    def test_utf8_width_and_invalid_public_text(self):
        for text, expected in [
            (" 你上当了。 ", "你上当了。"),
            ("一二三四五六七八九", "一二三四五六七八"),
            ("abcdefghijklmnopq", "abcdefghijklmnop"),
            ("H8 一二三四五六七!", "H8 一二三四五六"),
            ("A!冲四，接得住吗", "A!冲四，接得住吗"),
            ("I'll win 100%!", "I'll win 100%!"),
        ]:
            self.assertEqual(speech(text), expected)
        for text in ["", "  ", "a\tb", "a\nb", "<b>Hi", "\u202eX", "a\u200bb", "x🙂", "x.com", "WWW.X", None, 7]:
            self.assertEqual(speech(text), "")

    def test_only_the_first_valid_value_of_each_kind_counts(self):
        report = {}
        for invalid in [b"-1", b"101", b"+1", b"3.5", b"75%", b"1 2", b"", b"9" * 65500, "９".encode()]:
            collect(report, b"MESSAGE WINRATE " + invalid)
        collect(report, b"MESSAGE SAY \xff")
        self.assertEqual(report, {})
        collect(report, b"MESSAGE WINRATE 0")
        collect(report, b"MESSAGE WINRATE 100")
        collect(report, b"MESSAGE SAY First!")
        collect(report, b"MESSAGE SAY Another")
        self.assertEqual(report, {"winrate": 0, "say": "First!"})

    def test_language_variants_have_separate_limits_and_can_arrive_in_either_order(self):
        for reverse in (True, False):
            report = {}
            lines = [b"MESSAGE SAY abcdefghijklmnopq", "MESSAGE SAY_CN 一二三四五六七八九".encode()]
            collect(report, b"MESSAGE SAY_CN \xff")
            collect(report, b"MESSAGE SAY_EN ignored")
            for line in reversed(lines) if reverse else lines:
                collect(report, line)
            collect(report, b"MESSAGE SAY late")
            collect(report, "MESSAGE SAY_CN 迟了".encode())
            self.assertEqual(report, {"say": "abcdefghijklmnop", "say_cn": "一二三四五六七八"})

    def test_split_bytes_crlf_legacy_messages_and_reply_limit(self):
        brain = Brain(None, None, None)
        brain.readable = lambda _: True
        response = "DEBUG info\nMESSAGE legacy\nMESSAGE WINRATE 100\r\nMESSAGE SAY 好险！\r\n7,8\r\n".encode()
        report = {}
        with patch("worker.sandbox.os.read", side_effect=[response[:-10], response[-10:]]):
            self.assertEqual(brain.line(time.monotonic() + 1, report), "7,8")
        self.assertEqual(report, {"winrate": 100, "say": "好险！"})
        with (
            patch("worker.sandbox.os.read", return_value=b"MESSAGE " + b"a" * 4087 + b"\n"),
            self.assertRaisesRegex(Fault, "protocol"),
        ):
            brain.line(time.monotonic() + 1, {})

    @skipUnless(sys.platform == "linux", "Linux pipe accounting")
    def test_late_messages_in_both_buffers_do_not_leak_to_next_turn(self):
        recv, send = os.pipe()
        self.addCleanup(os.close, recv)
        self.addCleanup(os.close, send)
        brain = Brain(None, None, recv)
        brain.pending = b"MESSAGE SAY startup\nOK\nMESSAGE WINRATE 99\nMESSAGE SAY "
        self.assertEqual(brain.line(time.monotonic() + 1), "OK")
        os.write(send, b"late\nMESSAGE SAY partial")
        write = os.write

        def supply_input(_, command):
            write(send, b" tail\nMESSAGE SAY current\n4,2\nMESSAGE SAY late again\n")
            return len(command)

        report = {}
        with patch("worker.sandbox.freeze") as freeze, patch("worker.sandbox.os.write", side_effect=supply_input):
            self.assertEqual(brain.ask("TURN 7,7", report=report), "4,2")
        self.assertEqual(freeze.call_args_list, [call(None, False), call(None, True)])
        self.assertEqual(report, {"say": "current"})
        self.assertEqual(brain.pending, b"MESSAGE SAY late again\n")
