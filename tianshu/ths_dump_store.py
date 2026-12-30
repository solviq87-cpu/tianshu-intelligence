"""Private, immutable daily source receipts under the existing collection runtime.

The scheduler owns the reader and authorizes each import. Only the final
manifest replacement publishes a batch. A disposable disk sort handles
security-major Parquet without a second persistent database.
"""

from contextlib import closing, suppress
from datetime import datetime, time
from decimal import Context, Decimal
from hashlib import sha256
from itertools import groupby
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK
from .batch import capacity, writer
from .collection_state import _replace, decode, private_read
from .facts import _canonical, _check, _fingerprint, _previous, _text, _utc
from .ths import _date
from .ths_dump_rows import KINDS, normalize, validate


_SHA = re.compile("[0-9a-f]{64}")
_EXACT = Context(prec=600)


def _allowed(reader):
    now = reader.checked_time()
    _check(reader.plan.get("local_analysis_and_archive") is True and _text(reader.plan.get("evidence_ref")),
           "缺有效本地分析与留档许可")
    return now


def _scope(reader):
    _allowed(reader)
    parent = reader.path.parent
    _check(parent.absolute() == parent.resolve() and not parent.stat().st_mode & 0o077
           and parent.stat().st_uid == os.geteuid(), "原件目录须本人独占")
    grant = reader.plan.get("financial_api", {}).get("market_dumps", {})
    scope = _fingerprint([reader.path.name, reader.plan["evidence_ref"], grant.get("evidence_ref")])
    root = parent / ("market-dumps-" + scope)
    if root.exists() or root.is_symlink():
        _check(root.is_dir() and not root.is_symlink() and root.stat().st_uid == os.geteuid()
               and not root.stat().st_mode & 0o077, "原件存储目录不安全")
    return root


def _ledger(root):
    path = root/"manifest"
    initial = _fingerprint(["market-dumps-v1", root.name])
    if not path.exists() and not path.is_symlink():
        _check(not root.exists() or not any(root.glob("*.rows")), "缺少日线原件修订索引")
        return dict(head=initial, batches=[])
    document = decode(private_read(path))
    _check(isinstance(document, dict) and document.keys() == {"batches", "head"}
           and isinstance(document["batches"], list), "原件修订索引格式损坏")
    head = initial
    for batch in document["batches"]:
        _check(isinstance(batch, dict) and batch.keys() == {"previous", "summary", "parts"}
               and batch["previous"] == head, "原件修订顺序损坏")
        head = _fingerprint(batch)
    _check(document["head"] == head, "原件修订索引摘要损坏")
    return document


def _index(ledger, actions, cutoff):
    latest = {}
    for batch in ledger["batches"]:
        summary = batch["summary"]
        if (summary["kind"] == "adjustment-factors") == actions and summary["received"] <= cutoff:
            if actions:
                # Each factor file covers all events, including corrections and removals.
                latest.clear()
            latest.update(batch["parts"])
    return latest


def _raw(root, digest):
    _check(isinstance(digest, str) and _SHA.fullmatch(digest), "原件分片摘要无效")
    raw = private_read(root/(digest+".rows"))
    _check(sha256(raw).hexdigest() == digest, "日线原件摘要不符")
    return raw


def _snapshot(reader, as_of, actions):
    root = _scope(reader)
    when = parse_timestamp(as_of) if isinstance(as_of, str) else as_of
    _check(isinstance(when, datetime) and when.utcoffset() is not None and when <= _allowed(reader),
           "读取截止时间无效或尚未到达")
    return root, _index(_ledger(root), actions, _utc(when))


def read_day(reader, day, as_of, *, actions=False):
    """Use the latest revision received by the cutoff. Never forward-fill a gap."""
    _date(day)
    root, index = _snapshot(reader, as_of, actions)
    if day not in index:
        return {}
    rows = decode(_raw(root, index[day]))
    _check(all(r["trade_date"] == day for r in rows), "分片交易日期不符")
    return {r["entity_id"]: r for r in rows}


def window(reader, entity, days, as_of):
    """Caller supplies a verified ascending trading calendar. Return all or none."""
    _check(isinstance(entity, str) and STOCK.fullmatch(entity) and isinstance(days, (list, tuple)) and days,
           "窗口须提供有效证券和已核交易日历")
    root, index = _snapshot(reader, as_of, False)
    for day in days:
        _date(day)
    if any(a != _previous(b) for a, b in zip(days, days[1:])) or any(d not in index for d in days):
        return []
    # Inspect one security without materializing an entire multi-year universe.
    result = []
    marker = b'"entity_id":"' + entity.encode() + b'"'
    for day in days:
        raw = _raw(root, index[day])
        line = next((v for v in raw.splitlines() if marker in v), None)
        if line is None:
            return []
        row = decode(line.rstrip(b","))
        _check(row["trade_date"] == day and row["entity_id"] == entity, "窗口原件身份冲突")
        result.append(row)
    _allowed(reader)
    return result


def _rows(batch):
    if not isinstance(batch, dict):
        yield from batch
    elif isinstance(batch.get("thscode"), str):
        yield batch
    else:
        _check("thscode" in batch and all(isinstance(v, (tuple, list)) for v in batch.values()),
               "解码列格式无效")
        for values in zip(*batch.values(), strict=True):
            yield dict(zip(batch, values))


def _sort(con, reader, kind, batches, received, max_rows, max_bytes):
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("CREATE TABLE part(day TEXT, stock TEXT, raw BLOB NOT NULL, PRIMARY KEY(day,stock)) WITHOUT ROWID")
    count = size = 0
    for batch in batches:
        for source in _rows(batch):
            count += 1
            _check(count <= max_rows, "原件超过授权行数")
            if count % 8192 == 1:
                _allowed(reader)
            item = normalize(kind, source, received)
            # Equality ignores insignificant decimal zeroes, never a price difference.
            item = {k: v.normalize(context=_EXACT) if isinstance(v, Decimal) else v for k, v in item.items()}
            raw = _canonical(item).encode()
            size += len(raw) + 2
            _check(size <= max_bytes, "规范化原件超过授权容量")
            try:
                con.execute("""INSERT INTO part VALUES(?,?,?) ON CONFLICT(day,stock)
                    DO UPDATE SET raw=NULL WHERE raw!=excluded.raw""", (item["trade_date"], item["entity_id"], raw))
            except sqlite3.IntegrityError as exc:
                raise ValueError("同批同股同日原件冲突") from exc
    _check(count, "空批次不能覆盖历史原件")
    return [r[0] for r in con.execute("SELECT DISTINCT day FROM part ORDER BY day")]


def _increment(known, days):
    _check(known and len(days) <= 10 and len(set(days) & known.keys()) >= 3
           and days[-1] >= max(known) and max(known) in days and len(set(days)-known.keys()) <= 7
           and all(a == _previous(b) for a, b in zip(days, days[1:])),
           "缺连续增量、三日重叠或已有全量，超过七个交易日须重新取全量")


def needs_increment(reader):
    """A missing baseline or a gap over seven days must never trigger a full download."""
    _, known = _snapshot(reader, reader.checked_time(), False)
    day = reader.day
    if day in known:
        return False
    window = [day]
    for _ in range(9):
        window.insert(0, _previous(window[0]))
    _increment(known, window)
    return True


def _preview(reader, root, batches, received, digest, max_rows, max_bytes):
    """Count only observed securities. A preview is never an incremental baseline."""
    kind = "daily-k-10d"
    grant = reader.plan.get("financial_api", {}).get("market_dumps")
    validate(grant)
    _check(kind in grant["kinds"] and max_rows <= grant["max_rows"] and max_bytes <= grant["max_bytes"],
           "近十日预检未获许可或超出授权容量")
    _check(capacity(reader.path, 3 * max_bytes)["enough"], "临时预检空间不足")
    config = _fingerprint(reader.plan)
    # Stay outside the revision directory, including its writer lock and manifest.
    with TemporaryDirectory(dir=root.parent) as temp:
        sort = Path(temp)/"sort"
        sort.touch(mode=0o600)
        with closing(sqlite3.connect(sort)) as con:
            days = _sort(con, reader, kind, batches, received, max_rows, max_bytes)
            _check(len(days) <= 10 and all(a == _previous(b) for a, b in zip(days, days[1:]))
                   and datetime.combine(_date(days[-1]), time(15), CHINA) <= received,
                   "近十日预检须为连续且已收盘的交易日")
            by_day = dict(con.execute("SELECT day,COUNT(*) FROM part GROUP BY day ORDER BY day"))
            stocks, = con.execute("SELECT COUNT(DISTINCT stock) FROM part").fetchone()
            # Match the brackets and separators in the canonical daily shards.
            size, = con.execute("SELECT SUM(length(raw)+2) FROM part").fetchone()
            size += 2 * len(days)
            _check(size <= max_bytes, "日线分片超出授权容量")
    _check(_allowed(reader) >= received and _scope(reader) == root and _fingerprint(reader.plan) == config,
           "采集授权或接收时钟已改变")
    return dict(preview=True, published=False, kind=kind, digest=digest, received=_utc(received),
                rows=sum(by_day.values()), bytes=size, days=len(days), first=days[0], last=days[-1],
                securities=stocks, by_day=by_day)


def ingest(reader, kind, batches, received, *, digest, max_rows, max_bytes, preview=False):
    """Import decoded row groups. The caller verifies file SHA and authorization."""
    _check(type(preview) is bool and (not preview or kind == "daily-k-10d"), "仅近十日文件允许只读预检")
    root = _scope(reader)
    _check(kind in KINDS and isinstance(digest, str) and _SHA.fullmatch(digest)
           and all(type(v) is int and v > 0 for v in (max_rows, max_bytes)), "原件摘要、类型或容量无效")
    _check(isinstance(received, datetime) and received.utcoffset() is not None
           and parse_timestamp(reader.plan["valid_from"]) <= received <= _allowed(reader), "原件实收时间无效")
    if preview:
        return _preview(reader, root, batches, received, digest, max_rows, max_bytes)
    root.mkdir(mode=0o700, exist_ok=True)
    with writer(root/"manifest"), TemporaryDirectory(dir=root) as temp:
        ledger = _ledger(root)
        actions = kind == "adjustment-factors"
        at = _utc(received)
        entries = ledger["batches"]
        same = next((b for b in entries if b["summary"]["kind"] == kind
                     and b["summary"]["digest"] == digest), None)
        latest = max((b["summary"]["received"] for b in entries
                      if (b["summary"]["kind"] == "adjustment-factors") == actions), default="")
        _check(same is not None or at >= latest, "不能回填早于已登记修订的接收时间")
        known = _index(ledger, actions, at)
        sort = Path(temp)/"sort"
        sort.touch(mode=0o600)
        parts, count, size = {}, 0, 0
        with closing(sqlite3.connect(sort)) as con:
            days = _sort(con, reader, kind, batches, received, max_rows, max_bytes)
            if kind == "daily-k-10d" and not same:
                _increment(known, days)
            ordered = con.execute("SELECT day,raw FROM part ORDER BY day,stock")
            for day, group in groupby(ordered, key=lambda pair: pair[0]):
                records = [raw for _, raw in group]
                content = b"[\n" + b",\n".join(records) + b"\n]"
                size += len(content)
                count += len(records)
                _check(size <= max_bytes, "日线分片超出授权容量")
                key = parts[day] = sha256(content).hexdigest()
                if day in known:
                    old = _raw(root, known[day])
                    if kind == "daily-k-10d" and key != known[day] and not same:
                        original = {r["entity_id"] for r in decode(old)}
                        _check(original <= {r["entity_id"] for r in decode(content)},
                               "增量缺少已收证券，须核实全量修订，不能用残缺分片覆盖整日")
                if key != known.get(day):
                    _replace(Path(temp)/key, content)
        if same:
            _check(same["parts"] == parts and same["summary"]["received"] <= at, "同一文件摘要对应不同原件或收件回拨")
            for key in parts.values():
                _raw(root, key)
            _allowed(reader)
            return same["summary"]
        changed = sum(known[d] != parts[d] for d in known.keys() & parts.keys())
        if actions:
            changed += len(known.keys() - parts.keys())
        _check(not changed or at > latest, "同一时点存在冲突修订")
        summary = dict(kind=kind, digest=digest, received=at, rows=count, bytes=size,
                       days=len(parts), first=days[0], last=days[-1], revisions=changed)
        batch = dict(summary=summary, parts=parts, previous=ledger["head"])
        entries.append(batch)
        record = _canonical(dict(batches=entries, head=_fingerprint(batch))).encode()
        _check(capacity(root/"manifest", len(record))["enough"], "提交批次索引的可用空间不足")
        # Install the empty root before publishing the first immutable file.
        # A crash can then leave only unreferenced files, safe to reuse on retry.
        manifest = root/"manifest"
        if not manifest.exists():
            _replace(manifest, _canonical(dict(head=ledger["head"], batches=[])).encode())
        created = []
        try:
            for key in parts.values():
                target = root/(key+".rows")
                if target.exists() or target.is_symlink():
                    _raw(root, key)
                else:
                    os.replace(Path(temp)/key, target)
                    created.append(target)
            _check(_allowed(reader) >= received and _scope(reader) == root, "采集授权或接收时钟已改变")
            _replace(manifest, record)
        except BaseException:
            # A late exception after rename must not unlink a published day.
            if private_read(manifest) != record:
                for path in created:
                    with suppress(FileNotFoundError):
                        path.unlink()
            raise
        return summary
