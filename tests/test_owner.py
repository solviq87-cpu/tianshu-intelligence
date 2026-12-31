"""Local authentication tests. No account, live service or persistent test secret."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest

from tianshu import owner


class OwnerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "local.sqlite"
        self.db.touch(mode=0o600)
        self.now = datetime(2026, 7, 8, tzinfo=timezone.utc)
        self.password = secrets.token_urlsafe(24)
        self.target = secrets.token_hex(32)

    def test_first_setup_checks_private_storage_before_password_and_again_before_binding(self):
        from unittest.mock import patch
        from tianshu import owner_cli

        runtime = self.db.parent / "runtime"
        with patch.object(owner_cli, "_terminal"), patch.object(owner_cli, "_new_password",
                                                              return_value=self.password) as prompt:
            with patch.object(owner, "os", object()), self.assertRaisesRegex(ValueError, "权限校验"):
                owner_cli.owner_command(self.db, "init")
            prompt.assert_not_called()
            runtime.mkdir(exist_ok=True)
            runtime.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "runtime"):
                owner_cli.owner_command(self.db, "init")
            prompt.assert_not_called()
            runtime.chmod(0o700)

            def expose_directory():
                runtime.chmod(0o755)
                return self.password

            prompt.side_effect = expose_directory
            with self.assertRaisesRegex(ValueError, "runtime"):
                owner_cli.owner_command(self.db, "init")
            prompt.assert_called_once()
            self.assertFalse(any(self.db.parent.rglob("*.owner*")))
            runtime.chmod(0o700)
            owner.initialize(self.db, self.password, self.now)
            with self.assertRaisesRegex(ValueError, "不能重复初始化"):
                owner_cli.owner_command(self.db, "init")
            prompt.assert_called_once()
            self.assertTrue(owner.configured(self.db))

    def test_failed_first_setup_can_retry_after_space_is_available(self):
        import errno
        import sqlite3
        from unittest.mock import patch

        def one_page(path):
            con = sqlite3.connect(path)
            con.execute("PRAGMA max_page_count=1")
            return con

        for fault in (patch.object(owner.os, "fsync", side_effect=OSError(errno.ENOSPC, "disk full")),
                      patch.object(owner, "_connect", side_effect=one_page)):
            with fault, self.assertRaises(ValueError):
                owner.initialize(self.db, self.password, self.now)
            self.assertFalse(owner.configured(self.db))
            self.assertEqual(self.db.read_bytes(), b"")
        owner.initialize(self.db, self.password, self.now)
        self.assertTrue(owner.configured(self.db))

    def test_failed_first_setup_preserves_replaced_binding(self):
        from unittest.mock import patch

        marker = self.db.parent / "runtime" / (self.db.name + ".owner-bound")

        def changed(_):
            marker.unlink()
            marker.touch(mode=0o600)
            marker.write_bytes(b"replacement")
            raise OSError("interrupted")

        with patch.object(owner, "_connect", side_effect=changed), self.assertRaises(ValueError):
            owner.initialize(self.db, self.password, self.now)
        self.assertEqual(marker.read_bytes(), b"replacement")
        with self.assertRaises(ValueError):
            owner.initialize(self.db, self.password, self.now)

    def test_scheduler_without_posix_support_refuses_before_opening_private_files(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from tianshu import collection_state, scheduler

        args = SimpleNamespace(stop=False, once=True, profile=self.db)
        with patch.object(owner, "os", object()), patch.object(collection_state, "os", object()):
            with self.assertRaisesRegex(ValueError, "权限校验"):
                scheduler.execute(args)
            with self.assertRaisesRegex(ValueError, "权限校验"):
                collection_state.runtime(self.db)
        self.assertFalse((self.db.parent / "runtime").exists())

    def test_pair_exchange_is_single_use_and_revocable(self):
        self.assertFalse(owner.configured(self.db))
        with self.assertRaises(ValueError):
            owner.authenticate(self.db, None, self.now)
        owner.initialize(self.db, self.password, self.now)
        self.assertTrue(owner.configured(self.db))
        with self.assertRaises(ValueError):
            owner.initialize(self.db, self.password, self.now)
        code = owner.pairing_code(self.db, self.password, "本机设备", self.now)

        def exchange(_):
            try:
                return owner.pair(self.db, code, self.now)
            except ValueError:
                return None

        with ThreadPoolExecutor(2) as pool:
            session, = [token for token in pool.map(exchange, range(2)) if token]
        key = owner.authenticate(self.db, session, self.now)
        device, = owner.devices(self.db, self.password, self.now)
        self.assertEqual(device["device_id"], key)
        self.assertFalse(device["pending"])
        owner.revoke(self.db, self.password, key, self.now)
        with self.assertRaises(ValueError):
            owner.authenticate(self.db, session, self.now)
        self.assertEqual(self.db.read_bytes(), b"")

    def test_deadline_and_clock_rollback_do_not_revive_tokens(self):
        owner.initialize(self.db, self.password, self.now)
        grant = owner.pairing_code(self.db, self.password, "隔离设备", self.now)
        with self.assertRaises(ValueError):
            owner.pair(self.db, grant, self.now + timedelta(minutes=5))
        with self.assertRaises(ValueError):
            owner.pair(self.db, grant, self.now)
        code = owner.pairing_code(self.db, self.password, "隔离设备", self.now)
        session = owner.pair(self.db, code, self.now)
        end = self.now + timedelta(hours=12)
        owner.authenticate(self.db, session, end - timedelta(microseconds=1))
        for instant in (end, self.now):
            with self.assertRaises(ValueError):
                owner.authenticate(self.db, session, instant)

    def test_recovery_rotates_every_grant_and_never_records_plaintext(self):
        recovery = owner.initialize(self.db, self.password, self.now)
        original = owner.verify_owner(self.db, self.password, self.now)
        pairing = owner.pairing_code(self.db, self.password, "本机", self.now)
        session = owner.pair(self.db, pairing, self.now)
        confirmation = owner.challenge(self.db, self.password, "shadow_approve", self.target, self.now)
        updated = secrets.token_urlsafe(24)
        new = owner.recover(self.db, recovery, updated, self.now)
        self.assertNotEqual(new, recovery)
        self.assertEqual(original, owner.verify_owner(self.db, updated, self.now))
        with self.assertRaises(ValueError):
            owner.recover(self.db, recovery, self.password, self.now)
        with self.assertRaises(ValueError):
            owner.verify_owner(self.db, self.password, self.now)
        with self.assertRaises(ValueError):
            owner.authenticate(self.db, session, self.now)
        with self.assertRaises(ValueError):
            owner.consume_confirmation(self.db, confirmation, "shadow_approve", self.target, self.now)
        audit = owner.audit(self.db, updated, self.now)
        self.assertTrue(any(e["operation"] == "recover" and e["success"] for e in audit))
        self.assertTrue(any(not e["success"] for e in audit))
        stored = json.dumps(audit).encode() + b"".join(p.read_bytes() for p in self.db.parent.rglob("*") if p.is_file())
        for value in (self.password, updated, recovery, new, pairing, session, confirmation):
            self.assertFalse(value.encode() in stored)

    def test_confirmation_binds_action_object_and_deadline(self):
        owner.initialize(self.db, self.password, self.now)
        action = "shadow_rollback"
        for attempt, target, instant in (("shadow_reject", self.target, self.now),
                                         (action, secrets.token_hex(32), self.now),
                                         (action, self.target, self.now + timedelta(minutes=5))):
            code = owner.challenge(self.db, self.password, action, self.target, self.now)
            with self.assertRaises(ValueError):
                owner.consume_confirmation(self.db, code, attempt, target, instant)
            with self.assertRaises(ValueError):
                owner.consume_confirmation(self.db, code, action, self.target, self.now)
        code = owner.challenge(self.db, self.password, action, self.target, self.now)
        with self.assertRaises(ValueError):
            owner.pair(self.db, code, self.now)
        key = owner.consume_confirmation(self.db, code, action, self.target, self.now)
        self.assertEqual(len(key), 32)
        with self.assertRaises(ValueError):
            owner.consume_confirmation(self.db, code, action, self.target, self.now)

    def test_alias_insecure_permissions_and_incomplete_store_fail_closed(self):
        owner.initialize(self.db, self.password, self.now)
        folder = self.db.parent / "credentials"
        store, = folder.iterdir()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(store.stat().st_mode & 0o777, 0o600)
        alias = self.db.with_name("alias.sqlite")
        alias.symlink_to(self.db)
        with self.assertRaises(ValueError):
            owner.initialize(alias, self.password, self.now)
        store.chmod(0o640)
        with self.assertRaises(ValueError):
            owner.configured(self.db)
        store.chmod(0o600)
        store.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            owner.configured(self.db)
        store.unlink()
        with self.assertRaises(ValueError):
            owner.configured(self.db)
        with self.assertRaises(ValueError):
            owner.initialize(self.db, self.password, self.now)
