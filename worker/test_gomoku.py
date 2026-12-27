import io
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from .gomoku import Fault, place, validate
from .unpack import unpack


class RulesTests(TestCase):
    def test_overline_and_occupied_point(self):
        board = {(x, x): 0 for x in [1, 2, 3, 5, 6]}
        self.assertTrue(place(board, (4, 4), 0))
        with self.assertRaises(Fault):
            place(board, (4, 4), 1)

    def test_smoke_test_rejects_bad_replies_and_propagates_runtime_failures(self):
        for white, replies, reason in [
            (False, ["READY"], "protocol"),
            (False, ["OK", "move 7,7"], "protocol"),
            (False, ["OK", "15,7"], "illegal"),
            (True, ["OK", "7,7"], "illegal"),
            (False, [Fault("timeout")], "timeout"),
            (True, ["OK", Fault("crash")], "crash"),
        ]:
            with self.subTest(reason=reason, white=white):
                player = Mock(ms=0)
                player.ask.side_effect = replies
                with self.assertRaisesRegex(Fault, reason):
                    validate(player, white)

    def test_reject_unsafe_archive_entries(self):
        for name, kind in [("../outside", tarfile.REGTYPE), ("link", tarfile.SYMTYPE)]:
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w:gz") as package:
                item = tarfile.TarInfo(name)
                item.type = kind
                package.addfile(item)
            stream.seek(0)
            with TemporaryDirectory() as root, self.assertRaises(ValueError):
                unpack(stream, Path(root))
