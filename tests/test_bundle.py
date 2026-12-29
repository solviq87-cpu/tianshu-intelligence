"""Disposable, fictional business data and local identity only."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import unittest
import zlib

from tests.test_workbench import AS_OF, fixture
from tianshu.archive import list_runs, save
from tianshu.bundle import _HEADER, create_bundle, restore_bundle
from tianshu.owner import configured, initialize, pair, pairing_code
from tianshu.pipeline import analyze


class BundleTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db, self.package, self.target = root / "source.sqlite", root / "local.tsb", root / "new.sqlite"
        data, ref, permit = fixture()
        save(self.db, analyze(data, ref, AS_OF, permit), AS_OF)

    def test_private_roundtrip_both_migrations_and_no_device_binding(self):
        password = secrets.token_urlsafe(24)
        initialize(self.db, password, AS_OF)
        token = pair(self.db, pairing_code(self.db, password, "temporary-device", AS_OF), AS_OF)
        for version in (0, 1):
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute(f"PRAGMA user_version={version}")
            original = self.db.read_bytes()
            package = self.package.with_suffix(f".{version}.tsb")
            target = self.target.with_suffix(f".{version}.sqlite")
            info = create_bundle(self.db, package)
            self.assertEqual(original, self.db.read_bytes())
            self.assertEqual(info["migration_version"], version)
            self.assertEqual(info["compressed_bytes"], package.stat().st_size)
            self.assertEqual(package.stat().st_mode & 0o777, 0o600)
            raw = zlib.decompress(package.read_bytes()[_HEADER.size:])
            self.assertEqual(info["sha256"], sha256(raw).hexdigest())
            self.assertNotIn(b"temporary-device", raw)
            self.assertNotIn(token.encode(), raw)
            self.assertEqual(restore_bundle(package, target, max_bytes=info["database_bytes"]), info)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertFalse(configured(target))
            with closing(sqlite3.connect(target)) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (version,))
            self.assertEqual(list_runs(self.db, AS_OF), list_runs(target, AS_OF))
            with closing(sqlite3.connect(target)) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (1,))

    def test_foreign_store_and_stale_free_pages(self):
        sentinel = "private-device-" + secrets.token_hex(6)
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA secure_delete=OFF")
            con.execute("CREATE TABLE tokens(device TEXT)")
            con.execute("INSERT INTO tokens VALUES(?)", (sentinel,))
            con.commit()
            with self.assertRaises(ValueError):
                create_bundle(self.db, self.package)
            self.assertFalse(self.package.exists())
            con.execute("DROP TABLE tokens")
        create_bundle(self.db, self.package)
        self.assertNotIn(sentinel.encode(), zlib.decompress(self.package.read_bytes()[_HEADER.size:]))
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("ALTER TABLE signals ADD COLUMN password TEXT")
        with self.assertRaises(ValueError):
            create_bundle(self.db, self.package.with_suffix(".other"))

    def test_bounds_truncation_and_multiple_streams(self):
        size = create_bundle(self.db, self.package)["database_bytes"]
        with self.assertRaises(ValueError):
            restore_bundle(self.package, self.target, max_bytes=size-1)
        packed = self.package.read_bytes()
        header = list(_HEADER.unpack_from(packed))
        body = packed[_HEADER.size:]
        variants = [packed[:-1], packed + body, packed + b"x", packed[:3]]
        for index, bad in ((1, 99), (2, 99), (2, 1-header[2]), (3, 1), (4, bytes(32)), (5, bytes(32))):
            fields = header.copy()
            fields[index] = bad
            variants.append(_HEADER.pack(*fields) + body)
        for index, damaged in enumerate(variants):
            self.package.write_bytes(damaged)
            with self.subTest(index=index), self.assertRaises(ValueError):
                restore_bundle(self.package, self.target, max_bytes=size)
            self.assertFalse(self.target.exists())

    def test_matching_digest_still_requires_business_integrity(self):
        info = create_bundle(self.db, self.package)
        header = list(_HEADER.unpack_from(self.package.read_bytes()))
        snapshot = self.db.with_name("inconsistent.sqlite")
        snapshot.write_bytes(zlib.decompress(self.package.read_bytes()[_HEADER.size:]))
        with closing(sqlite3.connect(snapshot)) as con, con:
            con.execute("UPDATE signals SET entity_id='SZ:stock:990001'")
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        raw = snapshot.read_bytes()
        header[-1] = sha256(raw).digest()
        self.package.write_bytes(_HEADER.pack(*header) + zlib.compress(raw))
        with self.assertRaises(ValueError):
            restore_bundle(self.package, self.target, max_bytes=info["database_bytes"])
        self.assertFalse(self.target.exists())
        with self.assertRaises(ValueError):
            create_bundle(snapshot, self.target)
        self.assertFalse(self.target.exists())

    def test_capacity_and_existing_files_are_preserved(self):
        with self.assertRaises(ValueError):
            create_bundle(self.db, self.package, reserve_bytes=2**90)
        self.assertFalse(self.package.exists())
        size = create_bundle(self.db, self.package)["database_bytes"]
        original = self.package.read_bytes()
        with self.assertRaises(ValueError):
            create_bundle(self.db, self.package)
        self.assertEqual(original, self.package.read_bytes())
        with self.assertRaises(ValueError):
            restore_bundle(self.package, self.target, max_bytes=size, reserve_bytes=2**90)
        self.assertFalse(self.target.exists())
        self.target.symlink_to(self.db)
        with self.assertRaises(ValueError):
            restore_bundle(self.package, self.target, max_bytes=size)
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        self.target.write_bytes(b"existing")
        with self.assertRaises(ValueError):
            restore_bundle(self.package, self.target, max_bytes=size)
        self.assertEqual(self.target.read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
