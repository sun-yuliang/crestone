import tarfile
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, mock_open, patch

from arena.static.submit import pack

from . import main
from .fairness import fingerprint
from .observe import processor


class ProcessorTests(TestCase):
    def test_only_the_product_name_is_taken_from_the_host(self):
        report = "model name\t: AMD EPYC 9T95 192-Core Processor\nflags : avx2 avx512f\n"
        with patch.object(Path, "open", mock_open(read_data=report)):
            self.assertEqual(processor(), "AMD EPYC 9T95 (5th Gen EPYC, Zen 5c)")
        with patch.object(Path, "open", mock_open(read_data="model name : unknown brand\n")):
            self.assertEqual(processor(), "")


class PackageTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.entry = self.stage / "pbrain"
        self.entry.write_bytes(b"".join(bytes([i]) * 1024 for i in range(1, 33)))

    def test_repacking_and_small_edit(self):
        first = fingerprint(self.stage)
        self.entry.rename(self.stage / "renamed.py")
        self.assertEqual(fingerprint(self.stage), first)
        with (self.stage / "renamed.py").open("ab") as file:
            file.write(b"small change")
        second = fingerprint(self.stage)
        self.assertNotEqual(first, second)

    def test_pack_mode_and_private_files(self):
        path = self.root / "out.tar.gz"
        pack(self.stage, path)
        with tarfile.open(path) as archive:
            self.assertEqual(archive.getnames(), ["pbrain"])
            self.assertEqual(archive.getmember("pbrain").mode, 0o755)
        (self.stage / ".env").touch()
        with self.assertRaises(SystemExit):
            pack(self.stage, self.root / "next.tar.gz")
        self.assertFalse((self.root / "next.tar.gz").exists())

    def test_worker_checks_real_board_command_and_reports_stage(self):
        player = Mock(ms=0)
        player.ask.side_effect = ["OK", "7,7", "OK", "7,8", "OK", "10,13"]
        with (
            patch.object(main, "package", return_value=nullcontext((self.stage, None))),
            patch.object(main, "sandbox", return_value=nullcontext(player)),
        ):
            result = main.execute({"versions": [1]}, self.root, None, None)
        self.assertIn("BOARD\n9,13,2\n10,12,1\n10,13,2\nDONE", player.ask.call_args.args[0])
        self.assertEqual(result, {"status": "illegal", "stage": "BOARD"})
