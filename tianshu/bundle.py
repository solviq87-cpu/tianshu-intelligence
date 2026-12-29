"""Local, private, single-database compression. Digests detect damage, not authorship."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import struct
from tempfile import TemporaryDirectory
import zlib

from .archive import backup
from .storage import layout, MIGRATIONS

# One fixed-size header followed by exactly one zlib stream, with no member paths.
_MAGIC = b"TSDBZIP\0"
_FORMAT = 1
_HEADER = struct.Struct(">8sBBQ32s32s")
_CHUNK = 64 * 1024

def _schema(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("BEGIN")
        version, schema = layout(con)
        pages, = con.execute("PRAGMA page_count").fetchone()
        size, = con.execute("PRAGMA page_size").fetchone()
        signature = sha256(json.dumps(schema, separators=(",", ":")).encode()).digest()
        return version, signature, pages * size


def _space(folder, required, reserve):
    if type(reserve) is not int or reserve < 0:
        raise ValueError("保留容量须明确为非负整数字节")
    if shutil.disk_usage(folder).free < required + reserve:
        raise ValueError("可用空间不足以容纳临时副本并保留指定容量")


@contextmanager
def _paths(source, destination):
    try:
        src, dest = (Path(os.path.abspath(p)) for p in (source, destination))
        for path in (src, dest):
            if (path.resolve() != path or "credentials" in path.parts
                    or path.name.endswith((".owner.sqlite", ".owner-bound"))):
                raise ValueError("仅支持本机业务文件，不接受凭据目录或符号链接")
        if not stat.S_ISREG(src.lstat().st_mode) or os.path.lexists(dest):
            raise ValueError("来源须为普通文件，目标须为全新路径")
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=dest.parent) as folder:
            yield src, dest, Path(folder)
    except (OSError, sqlite3.Error, struct.error, zlib.error, OverflowError, RuntimeError) as exc:
        raise ValueError("本机归档或恢复失败，请检查文件、权限与可用容量") from exc


def _info(version, schema, size, digest, compressed):
    return dict(format_version=_FORMAT, migration_version=version, schema_sha256=schema.hex(),
                database_bytes=size, sha256=digest.hex(), compressed_bytes=compressed)


def create_bundle(db, destination, *, reserve_bytes=0):
    """Use the validated SQLite snapshot. Publish a private file without replacement."""
    with _paths(db, destination) as (source, target, folder):
        _, _, size = _schema(source)
        # Snapshot plus scratch space for compaction of that private copy.
        _space(folder, 3*size + _HEADER.size, reserve_bytes)
        snapshot, compressed = folder / "business.sqlite", folder / "bundle"
        backup(source, snapshot)
        _, _, size = _schema(snapshot)
        _space(folder, 2*size + _HEADER.size, reserve_bytes)
        # Remove deleted records, stale freed pages and slack on the copy only.
        with closing(sqlite3.connect(snapshot)) as con:
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("VACUUM")
        version, schema, size = _schema(snapshot)
        if snapshot.stat().st_size != size:
            raise ValueError("业务库分页与文件长度不一致")
        checksum, encoder = sha256(), zlib.compressobj()
        compressed.touch(mode=0o600, exist_ok=False)
        with snapshot.open("rb") as raw, compressed.open("r+b") as stream:
            stream.seek(_HEADER.size)
            while chunk := raw.read(_CHUNK):
                checksum.update(chunk)
                block = encoder.compress(chunk)
                if block:
                    _space(folder, len(block), reserve_bytes)
                    stream.write(block)
            block = encoder.flush()
            _space(folder, len(block) + _HEADER.size, reserve_bytes)
            stream.write(block)
            stream.seek(0)
            digest = checksum.digest()
            stream.write(_HEADER.pack(_MAGIC, _FORMAT, version, size, schema, digest))
            stream.flush()
            os.fsync(stream.fileno())
        result = _info(version, schema, size, digest, compressed.stat().st_size)
        _space(folder, 0, reserve_bytes)
        os.link(compressed, target)
        return result


def _unpack(stream, snapshot, max_bytes, reserve):
    magic, fmt, version, size, schema, digest = _HEADER.unpack(stream.read(_HEADER.size))
    if magic != _MAGIC or fmt != _FORMAT or version not in MIGRATIONS:
        raise ValueError("归档格式或迁移版本不受支持")
    if not 0 < size <= max_bytes:
        raise ValueError("声明的解压大小超出指定范围")
    _space(snapshot.parent, 2*size, reserve)
    checksum, decoder, total = sha256(), zlib.decompressobj(), 0
    snapshot.touch(mode=0o600, exist_ok=False)
    with snapshot.open("wb") as output:
        while not decoder.eof:
            chunk = decoder.unconsumed_tail or stream.read(_CHUNK)
            if not chunk:
                raise ValueError("归档载荷已截断")
            block = decoder.decompress(chunk, min(_CHUNK, size - total + 1))
            total += len(block)
            if total > size:
                raise ValueError("实际解压大小超过声明值")
            checksum.update(block)
            output.write(block)
    if decoder.unused_data or stream.read(1) or total != size or checksum.digest() != digest:
        raise ValueError("归档长度、摘要或结尾不符")
    if _schema(snapshot) != (version, schema, size):
        raise ValueError("解压后的迁移版本、表结构或分页与归档不符")
    return _info(version, schema, size, digest, stream.tell())


def restore_bundle(source, destination, *, max_bytes, reserve_bytes=0):
    """Bound expansion first. The existing backup path checks every business domain."""
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("必须指定正整数解压字节上限")
    with _paths(source, destination) as (package, target, folder):
        siblings = [target.with_name(target.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
        siblings.extend([target.parent / "credentials" / (target.name + ".owner.sqlite"),
                         target.parent / "runtime" / (target.name + ".owner-bound")])
        if any(os.path.lexists(p) for p in siblings):
            raise ValueError("恢复路径已有数据库附属文件或身份绑定，请使用全新路径")
        snapshot = folder / "business.sqlite"
        with package.open("rb") as stream:
            result = _unpack(stream, snapshot, max_bytes, reserve_bytes)
        _space(folder, result["database_bytes"], reserve_bytes)
        backup(snapshot, target)
        return result
