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

    def test_license_and_removal_preserve_veto_and_positions(self):
        from tianshu.research_watch import licensed
        from tianshu.session_store import _Priorities, _apply_priorities
        with TemporaryDirectory() as root:
            folder = Path(root)
            (folder/"runtime").mkdir(mode=0o700)
            db = folder/"desk.sqlite"
            entity = "SH:stock:600000"
            preferences(db, ("600000.SH", True))
            preferences(db, ("000001.SZ", True))
            scope = licensed(db, {entity: {}})
            self.assertEqual(scope, {entity})
            p = _Priorities(set(), set(), {}, {}, None, {}, frozenset(scope))
            row = dict(entity_id=entity, status="风险拦截", events=[], focus=False)
            _apply_priorities([row], p, None)
            self.assertTrue(row["personal_watch"])
            self.assertEqual(row["status"], "风险拦截")
            preferences(db, ("600000.SH", False))
            p = p._replace(personal=frozenset(licensed(db, {entity: {}})))
            _apply_priorities([row], p, None)
            self.assertNotIn("priority", row)
            _apply_priorities([row], p._replace(tracked={entity}), None)
            self.assertTrue(row["priority"])
