"""Optional single-file reader for the documented Financial-API Market Dumps schemas."""

from base64 import b64decode
from io import BytesIO
from os import PathLike

from .facts import _check
from .ths_dump_rows import _ACTION, _PRICES

_BATCH = 8192
_GROUP_BYTES = 256 << 20
_FOOTER_BYTES = 16 << 20
_OPTIONS = dict(pre_buffer=False, arrow_extensions_enabled=False, page_checksum_verification=True,
                schema_depth_limit=2, thrift_string_size_limit=_FOOTER_BYTES, thrift_container_size_limit=65536)


def _metadata(pq, stream, limit):
    _check(not isinstance(stream, (str, bytes, PathLike)), "只接受本地原件流")
    size = stream.seek(0, 2)
    stream.seek(0)
    _check(12 < size <= limit and stream.read(4) == b"PAR1", "文件无效")
    stream.seek(-8, 2)
    tail = stream.read(8)
    length = int.from_bytes(tail[:4], "little")
    start = size - 8 - length
    _check(tail[4:] == b"PAR1" and start >= 4 and 0 < length <= _FOOTER_BYTES, "元数据超限或无效")
    stream.seek(start)
    footer = stream.read(length)
    # Even with arrow_extensions_enabled=False, opening ARROW:schema may invoke
    # registered deserializers. Hide the key in a bounded copy before opening
    # metadata. Read data from the original descriptor with this metadata only.
    key, masked = b"ARROW:schema", b"SKIP_:schema"
    _check(len(footer) == length and footer.count(key) <= 1 and masked not in footer, "元数据冲突")
    source = BytesIO(b"PAR1" + footer.replace(key, masked) + tail)
    with pq.ParquetFile(source, **_OPTIONS) as file:
        meta = file.metadata
        if key in footer:
            encoded = meta.metadata[masked]
            _check(b"ARROW:extension:" not in b64decode(encoded, validate=True), "不接受扩展类型")
        return meta, start


def _schema(pa, schema, actions):
    labels = {"thscode", "currency"} | ({"ticker"} if actions else {"interval", "adjusted"})
    date = "ex_date_ms" if actions else "date_ms"
    numbers = set(_ACTION) if actions else {*_PRICES, "volume", "turnover"}
    _check(set(schema.names) == labels | {date} | numbers and len(schema) == len(set(schema.names)),
           "导出列不完整、重复或多余")
    _check(schema.field(date).type == pa.int64() and all(schema.field(k).type == pa.string() for k in labels),
           "日期或标识类型不符")
    for name in numbers:
        dtype = schema.field(name).type
        _check(dtype in (pa.int32(), pa.int64(), pa.float64()) or pa.types.is_decimal(dtype), "数值类型不符")


def _audit(meta, end, rows, limit):
    _check(0 < meta.num_row_groups <= meta.num_rows <= rows, "行数超限")
    count = total = 0
    for i in range(meta.num_row_groups):
        group = meta.row_group(i)
        count += group.num_rows
        total += group.total_byte_size
        _check(0 < group.num_rows and count <= rows and 0 < group.total_byte_size <= _GROUP_BYTES
               and total <= limit and group.num_columns == meta.num_columns, "行组容量超限")
        uncompressed = 0
        for j in range(group.num_columns):
            part = group.column(j)
            offset = part.dictionary_page_offset if part.has_dictionary_page else part.data_page_offset
            _check(not part.file_path and part.num_values == group.num_rows and part.total_uncompressed_size > 0
                   and 4 <= offset <= part.data_page_offset < offset + part.total_compressed_size <= end,
                   "列块不在当前文件内")
            uncompressed += part.total_uncompressed_size
        _check(uncompressed == group.total_byte_size, "行组大小不符")
    _check(count == meta.num_rows, "行组总数不符")


def decoder(kind, grant):
    """Bind before signing. Reject missing dependencies even when no bytes have arrived."""
    from .ths_dump_rows import validate
    validate(grant)
    _check(kind in grant["kinds"], "导出种类未获准")
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except Exception:
        raise ValueError("须在私有环境安装核准版本的 PyArrow") from None
    _check(pa.__version__ == "27.0.0", "PyArrow 版本与核准版本不符")
    max_rows, limit, file_limit = grant["max_rows"], grant["max_bytes"], grant["max_file_bytes"]

    def batches(stream):
        try:
            meta, end = _metadata(pq, stream, file_limit)
            with pq.ParquetFile(stream, metadata=meta, **_OPTIONS) as file:
                _schema(pa, file.schema_arrow, kind == "adjustment-factors")
                _audit(meta, end, max_rows, limit)
                count = size = 0
                for batch in file.iter_batches(batch_size=_BATCH, use_threads=False):
                    count += batch.num_rows
                    size += batch.nbytes
                    _check(0 < batch.num_rows <= _BATCH and count <= meta.num_rows
                           and batch.nbytes <= _GROUP_BYTES and size <= limit, "实际解码量超限")
                    batch.validate(full=True)
                    yield batch.to_pydict()
                _check(count == meta.num_rows, "解码行数不符")
        except Exception:
            raise ValueError("Parquet 文件不符合核准格式、完整性或容量要求") from None

    return batches
