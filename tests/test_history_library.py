from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from tianshu.history_library import Library
from tianshu.history_local import _RECORD


class Publication(TestCase):
    def test_append_corruption_and_recovery(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"input"
            path.touch(mode=0o600)
            def load(spec, reuse):
                days = spec.read_bytes()
                raw = b"".join(_RECORD.pack(day, 1, 1, 1, 1, 1., 1, 0) for day in days)
                date = str(days[-1])
                return dict(day=date), dict(day=date, stats={}, rows=[]), {"a": (raw,)}
            lib = Library(path, load)
            path.write_bytes(bytes([1, 2]))
            current = lib.read()
            self.assertIs(lib.read(), current)
            path.write_bytes(bytes([1, 3]))
            self.assertTrue(lib.read()[1]["stale"])
            self.assertIs(lib.read()[2], current[2])
            path.write_bytes(bytes([2, 3]))
            new = lib.read()
            self.assertEqual(new[1]["day"], "3")
            self.assertEqual(new[0]["generation"], new[1]["generation"])
            path.write_bytes(bytes([1, 2]))
            self.assertEqual(lib.read()[1]["day"], "3")

    def test_partial_topic_replacement(self):
        from tianshu.history_topics import Windows
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"input"
            path.touch(mode=0o600)

            def load(spec, reuse):
                data = Windows()
                data.topics = ({"a":dict(enumerate(spec.read_bytes()))},)
                return None, dict(day="1", stats={}, rows=[], cycle={"ok":True}), data

            lib = Library(path, load)
            path.write_bytes(b"12")
            current = lib.read()
            for conflict in (b"1", b"13"):
                path.write_bytes(conflict)
                self.assertTrue(lib.read()[1]["stale"])
                self.assertIs(lib.read()[2], current[2])
            path.write_bytes(b"123")
            self.assertNotIn("stale", lib.read()[1])
