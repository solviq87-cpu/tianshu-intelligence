"""In-memory Parquet only. No provider, keys, local downloads or signed tickets."""
from io import BytesIO
import sys
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.test_ths_dump_rows import AT, DAILY, EVENT
from tianshu import ths_parquet
from tianshu.ths_dump_rows import normalize
from tianshu.ths_dump_store import _rows

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:
    pa = None


GRANT = dict(kinds=["daily-k", "daily-k-10d", "adjustment-factors"], evidence_ref="unit-offline",
             max_file_bytes=4 << 20, max_bytes=4 << 20, max_rows=10000, use_daily=True, download_host=None)


def parquet(table, **options):
    stream = BytesIO()
    pq.write_table(table, stream, write_page_checksum=True, **options)
    return stream.getvalue()


class Binding(TestCase):
    def test_dependency_and_permission_before_receipt(self):
        with patch.dict(sys.modules, pyarrow=None), self.assertRaises(ValueError):
            ths_parquet.decoder("daily-k", GRANT)
        with self.assertRaises(ValueError):
            ths_parquet.decoder("adjustment-factors", GRANT | dict(kinds=["daily-k"]))


@skipUnless(pa and pa.__version__ == "27.0.0", "requires optional approved PyArrow 27.0.0")
class ParquetTests(TestCase):
    def decode(self, raw, kind="daily-k", **limits):
        stream = BytesIO(raw)
        batches = list(ths_parquet.decoder(kind, GRANT | limits)(stream))
        self.assertFalse(stream.closed)
        return batches

    def test_actual_column_batches_and_nullable_action(self):
        data = pa.Table.from_pylist([DAILY] * 8193)
        raw = parquet(data, compression="ZSTD", row_group_size=3000)
        for kind in ("daily-k", "daily-k-10d"):
            batches = self.decode(raw, kind)
            self.assertEqual([len(b["thscode"]) for b in batches], [8192, 1])
            self.assertEqual(normalize(kind, next(_rows(batches[1])), AT), normalize(kind, DAILY, AT))
        other = EVENT | dict(allotment_ratio=None)
        raw = parquet(pa.Table.from_pylist([EVENT, other]), compression="NONE", store_schema=False)
        batch, = self.decode(raw, "adjustment-factors")
        self.assertEqual(list(_rows(batch)), [EVENT, other])
        self.assertRaises(ValueError, self.decode, raw)

    def test_sizes_truncation_page_integrity_and_external_column(self):
        raw = parquet(pa.Table.from_pylist([DAILY, DAILY]), row_group_size=1)
        meta = pq.read_metadata(BytesIO(raw))
        first = meta.row_group(0)
        for limits in (dict(max_rows=1), dict(max_file_bytes=len(raw)-1), dict(max_bytes=first.total_byte_size)):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                self.decode(raw, **limits)
        with patch.object(ths_parquet, "_GROUP_BYTES", first.total_byte_size-1), self.assertRaises(ValueError):
            self.decode(raw)
        column = first.column(0)
        broken = bytearray(raw)
        broken[column.dictionary_page_offset + column.total_compressed_size - 1] ^= 1
        meta.set_file_path("private-external-column")
        linked = BytesIO()
        meta.write_metadata_file(linked)
        embedded = raw[:-meta.serialized_size-8] + linked.getvalue()[4:]
        for bad in (raw[1:], raw[:-1], broken, embedded):
            with self.assertRaises(ValueError) as error:
                self.decode(bad)
            self.assertNotIn("private-external-column", str(error.exception))

    def test_strict_schema_and_no_implicit_scalar_coercion(self):
        table = pa.Table.from_pylist([DAILY])
        for invalid in (table.slice(0, 0), table.drop(["volume"]), table.append_column("unexpected", [[1]]),
                        table.append_column("volume", [pa.array([1])]),
                        pa.Table.from_pylist([DAILY | dict(volume=True)]),
                        pa.Table.from_pylist([DAILY | dict(turnover="10350.50")]),
                        pa.Table.from_pylist([DAILY | dict(thscode=["600001.SH"])]),
                        pa.Table.from_pylist([DAILY | dict(date_ms=AT)])):
            with self.subTest(schema=invalid.schema), self.assertRaises(ValueError):
                self.decode(parquet(invalid))
        with patch.object(pa, "__version__", "unapproved"), self.assertRaises(ValueError):
            ths_parquet.decoder("daily-k", GRANT)

    def test_custom_extension_never_deserialized_even_on_metadata_open(self):
        calls = []

        class Probe(pa.ExtensionType):
            def __init__(self):
                super().__init__(pa.string(), "tianshu.offline-probe")

            def __arrow_ext_serialize__(self):
                return b""

            @classmethod
            def __arrow_ext_deserialize__(cls, storage, serialized):
                calls.append(True)
                return cls()

        probe = Probe()
        pa.register_extension_type(probe)
        self.addCleanup(pa.unregister_extension_type, probe.extension_name)
        array = pa.ExtensionArray.from_storage(probe, pa.array([DAILY["thscode"]]))
        raw = parquet(pa.Table.from_pylist([DAILY]).set_column(0, "thscode", array))
        calls.clear()
        with self.assertRaises(ValueError):
            self.decode(raw)
        self.assertEqual(calls, [])
