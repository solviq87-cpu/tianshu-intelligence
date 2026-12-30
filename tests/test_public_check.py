"""Synthetic Git objects only. The application's repository is never opened."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/check_public.py"


class PublicCheckTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
        self.git("init", "--quiet", "--template=")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.base, env=self.env, capture_output=True,
                              text=True, check=True).stdout.strip()

    def stage(self, name, content):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self.git("add", "--", name)
        return path

    def check(self, result, *args, hidden="private-sentinel"):
        scan = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *args],
                              cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertNotIn(hidden, scan.stdout + scan.stderr)
        self.assertEqual(scan.returncode, result, scan.stdout + scan.stderr)
        return scan.stderr

    def test_staged_bytes_fixed_tree_and_redaction(self):
        marker = "private-sentinel"
        path = self.stage("examples/one.json", json.dumps({"api_key": marker}))
        bad = self.git("write-tree")
        path.write_text("{}")
        self.assertIn("凭据", self.check(1))
        self.git("add", "--", "examples/one.json")
        good = self.git("write-tree")
        path.write_text(json.dumps({"client_secret": marker}))
        self.check(0)
        self.check(0, "--tree", good)
        self.check(1, "--tree", bad)
        self.check(2, "--tree", "0" * 40)
        self.check(2, "--tree", "private-sentinel")

    def test_sensitive_examples_even_in_ordinary_files(self):
        for name, data in {
            "nested/Private/private-sentinel.txt": "not a credential",
            "examples/.env.local": "private-sentinel",
            "samples/log.md": "2020-01-02 10:20:00 INFO " + "private-sentinel",
            "example.ini": "APP_SECRET=" + "private-sentinel",
            "nested/header.txt": "Authorization: Bearer " + "private-sentinel",
            "samples/key.txt": "-----BEGIN " + "PRIVATE KEY-----\nprivate-sentinel",
            "samples/cache.json": json.dumps(dict(quantity=100, cost=10, sellable=0)),
            "reports/copy.csv": "证券代码,持仓数量,成本价\n990000,20,4",
            "dump.txt": "\x00private-sentinel",
        }.items():
            with self.subTest(name=name):
                self.stage(name, data)
                self.check(1)
                self.git("rm", "--cached", "--", name)

    def test_existing_synthetic_examples_and_non_regular_entries(self):
        for name in ("examples/synthetic.json", "examples/reference.json", "tests/test_feishu.py"):
            self.stage(name, (ROOT / name).read_text())
        self.check(0)
        (self.base / "link").symlink_to("private-sentinel")
        self.git("add", "link")
        self.assertIn("非普通文件", self.check(1))
