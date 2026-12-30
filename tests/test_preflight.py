"""Temporary verifier and ephemeral OpenSSH signer only. Nothing is published."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from zipfile import ZipFile

from tools.release_preflight import rehearse


@skipUnless(os.name == "posix" and Path("/usr/bin/ssh-keygen").exists(), "needs offline OpenSSH")
class PreflightTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.log = self.root / "checks.jsonl"
        self.log.touch(mode=0o600)
        self.key = self.root / "temporary"
        self.ssh("-t", "ed25519", "-N", "", "-f", self.key)
        pub = self.key.with_suffix(".pub").read_text().split()
        self.write("allowed_signers", "owner " + " ".join(pub[:2]) + "\n")
        self.package, target = self.bundle("a")
        self.rollback, fallback = self.bundle("b")
        node = dict(target="offline", rollback=fallback)
        self.write("node.json", json.dumps(node))
        now = datetime.now(timezone.utc)
        self.request = dict(node, nonce="c"*32, artifact=target,
                            valid_from=(now-timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            valid_until=(now+timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def write(self, name, data):
        path = self.root / name
        path.touch(mode=0o600)
        path.write_text(data)
        return path

    def ssh(self, *args):
        subprocess.run(["/usr/bin/ssh-keygen", "-q", *args], stdin=subprocess.DEVNULL,
                       capture_output=True, check=True, timeout=10, env={"LANG": "C"})

    def bundle(self, key):
        path = self.root / (key+".zip")
        with ZipFile(path, "w") as z:
            z.comment = (key*40).encode()
            z.writestr("example", key)
        return path, dict(commit=key*40, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    def signed(self, **change):
        file = self.write("request", json.dumps(self.request | change))
        sig = file.with_suffix(".sig")
        sig.unlink(missing_ok=True)
        self.ssh("-Y", "sign", "-f", self.key, "-n", "tianshu-preflight-v1", file)
        sig.chmod(0o600)
        return self.root, file, sig, self.package, self.rollback

    def test_signed_input_cannot_choose_node_baseline_or_outlive_window(self):
        for change in (dict(target="other"), dict(valid_until=self.request["valid_from"]),
                       dict(rollback=self.request["artifact"]),
                       dict(artifact=self.request["artifact"] | {"commit": "e"*40})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                rehearse(*self.signed(**change))
        args = self.signed()
        args[1].write_text(json.dumps(self.request | {"nonce": "d"*32}))
        with self.assertRaises(ValueError):
            rehearse(*args)
        args = self.signed()
        for artifact in [self.rollback, self.package]:
            data = artifact.read_bytes()
            artifact.write_bytes(data+b"x")
            with self.assertRaises(ValueError):
                rehearse(*args)
            artifact.write_bytes(data)
        rehearse(*args)
        with self.assertRaises(ValueError):
            rehearse(*args)
        records = [json.loads(row) for row in self.log.read_text().splitlines()]
        self.assertEqual(len(records), 9)
        self.assertEqual([r["spent"] for r in records if r["spent"]], [self.request["nonce"]])
        self.log.unlink()
        with self.assertRaises(OSError):
            rehearse(*args)
        self.assertFalse(self.log.exists())
