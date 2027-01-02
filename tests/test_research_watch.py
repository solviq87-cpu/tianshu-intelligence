from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tianshu.research_watch import preferences


class ResearchPreferences(TestCase):
    def test_private_idempotent_and_separate(self):
        with TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "runtime").mkdir(mode=0o700)
            db = folder / "one.sqlite"
            for _ in range(2):
                self.assertEqual(preferences(db, ("600000.SH", True)), ["600000.SH"])
            self.assertEqual(preferences(db), ["600000.SH"])
            self.assertFalse(db.exists())
            self.assertEqual(preferences(folder / "other.sqlite"), [])
            self.assertEqual(preferences(db, ("600000.SH", False)), [])
            file = next((folder / "runtime").iterdir())
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            file.write_text("invalid")
            with self.assertRaises(ValueError):
                preferences(db, ("600000.SH", True))
            self.assertEqual(file.read_text(), "invalid")
