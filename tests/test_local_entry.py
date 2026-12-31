"""Disposable exports only. No real owner, listener or provider."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
import os

from tools import start_local


class LocalEntryTests(TestCase):
    def setUp(self):
        if not hasattr(os, "geteuid"):
            self.skipTest("local entry needs POSIX file ownership")
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.messages = self.enterContext(patch("builtins.print"))
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.sha = "a" * 40
        self.name = "tianshu-dev-" + self.sha[:12]
        self.zip = self.root / (self.name + ".zip")
        self.export()

    def export(self, extra=None):
        with ZipFile(self.zip, "w") as file:
            file.comment = self.sha.encode("ascii")
            file.writestr(self.name + "/tianshu/", b"")
            file.writestr(self.name + "/tianshu/__main__.py", b"# offline")
            if extra:
                file.writestr(self.name + "/" + extra, b"# unexpected")
        (self.root / "current.sha256").write_text(sha256(self.zip.read_bytes()).hexdigest() + "  " + self.zip.name)

    def test_restart_preserves_data_and_rejects_changed_code_without_overwriting_it(self):
        project = start_local.prepare(self.root, self.home)
        (project / "runtime").mkdir()
        sample = project / "runtime" / "test"
        sample.write_text("unchanged")
        with patch.object(start_local, "_run") as invoke, patch.object(start_local.socket, "create_connection") as call:
            start_local.choose(project, "2")
            invoke.assert_not_called()
            call.assert_not_called()
            self.assertIn("未请求行情", self.messages.call_args.args[0])
        self.assertEqual(start_local.prepare(self.root, self.home), project)
        module = project / "tianshu" / "__main__.py"
        module.write_text("# retained")
        with self.assertRaises(ValueError):
            start_local.prepare(self.root, self.home)
        self.assertEqual(module.read_text(), "# retained")
        self.assertEqual(sample.read_text(), "unchanged")

    def test_bad_bytes_and_parent_paths_never_expand(self):
        self.zip.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            start_local.prepare(self.root, self.home)
        self.export("../private/entry")
        with self.assertRaises(ValueError):
            start_local.prepare(self.root, self.home)
        self.assertFalse(list(self.home.iterdir()))

    def test_same_device_check_never_sends_a_query(self):
        with patch.object(start_local.socket, "create_connection") as call:
            client = call.return_value.__enter__.return_value
            start_local.choose(self.root, "6")
            call.assert_called_once_with(("127.0.0.1", 17709), timeout=2)
            self.assertFalse(client.mock_calls)
            self.assertIn("未发送行情请求", self.messages.call_args.args[0])
