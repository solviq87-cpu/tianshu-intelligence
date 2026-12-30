import ast
from graphlib import TopologicalSorter
import subprocess
import sys
import unittest
from pathlib import Path

from contracts.observation import validate_observation


class ArchitectureTests(unittest.TestCase):
    def test_application_imports_are_acyclic_including_local_imports(self):
        root = Path(__file__).resolve().parents[1] / "tianshu"
        graph = TopologicalSorter()
        for path in root.glob("*.py"):
            module = "tianshu." + path.stem
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    prefix = ("tianshu." if node.level else "") + (node.module or "")
                    targets = [prefix.rstrip(".") + "." + name.name for name in node.names]
                elif isinstance(node, ast.Import):
                    targets = [name.name for name in node.names]
                else:
                    continue
                for target in targets:
                    if target.startswith("tianshu."):
                        graph.add(module, ".".join(target.split(".")[:2]))
        graph.prepare()  # Raises CycleError with the offending path.


class ObservationContractTests(unittest.TestCase):
    def setUp(self):
        self.item = {
            "schema_version": 0,
            "entity_id": "synthetic:example",
            "source": "synthetic-test",
            "source_time": "2020-01-01T00:00:00Z",
            "received_time": "2020-01-01T00:00:01Z",
            "quality": "available",
            "payload": {"example": 1},
        }

    def reject(self, **changes):
        with self.assertRaises(ValueError):
            validate_observation(dict(self.item, **changes))

    def test_frozen_bytes_preserve_decimal_scale_types_controls_and_unicode(self):
        from decimal import Decimal
        from tianshu.facts import _canonical
        payload = {"中文": "a\\b\n\t\"😀", "a": [None, False, True, -3, Decimal("1.2300"), Decimal("1E+3")]}
        self.assertEqual(_canonical(payload), r'{"a":[null,false,true,-3,1.2300,1E+3],"中文":"a\\b\n\t\"😀"}')
        for value in (Decimal("NaN"), Decimal("Infinity"), float("nan")):
            with self.assertRaises(ValueError):
                _canonical({"a": value})

    def test_valid(self):
        validate_observation(self.item)

    def test_stale_explicit(self):
        validate_observation(dict(self.item, quality="stale"))

    def test_missing_explicit(self):
        validate_observation(dict(self.item, quality="missing",
                                  source_time=None, payload=None))

    def test_error_explicit(self):
        validate_observation(dict(self.item, quality="error",
                                  source_time=None, payload=None))

    def test_no_fabricated_source_time(self):
        self.reject(source_time=None)

    def test_no_future_source_time(self):
        self.reject(source_time="2020-01-01T00:00:02Z")

    def test_timezone_required(self):
        self.reject(received_time="2020-01-01T00:00:01")

    def test_entity_identity_required(self):
        self.reject(entity_id="")

    def test_no_empty_available_data(self):
        self.reject(payload={})

    def test_failed_data_cannot_carry_payload(self):
        self.reject(quality="error")

    def test_unknown_quality(self):
        self.reject(quality="assumed")

    def test_unknown_schema(self):
        self.reject(schema_version=1)

    def test_unexpected_fields(self):
        self.reject(unexpected="extra")


class ReleaseControlTests(unittest.TestCase):
    def test_release_denied_even_with_arguments(self):
        path = Path(__file__).resolve().parents[1] / "tools" / "release_preflight.py"
        for args in ([], ["--approve"], ["--force"]):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, str(path), *args],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn("RELEASE DENIED", result.stderr)


if __name__ == "__main__":
    unittest.main()
