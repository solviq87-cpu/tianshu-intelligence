"""Publish consistent, pinned local history generations without changing source files."""
from hashlib import sha256
from threading import Lock

from .collection_state import private_read
from .collection_state import _RECORD
from .facts import _check


def validate(old, new):
    research, market, windows = new
    before, prior, saved = old
    if before and not before.get("error"):
        _check(research and not research.get("error") and research["day"] >= before["day"], "研究回退")
    if not prior or prior.get("error"):
        return
    _check(market and not market.get("error") and market["day"] >= prior["day"], "交易日回退")
    stats = market["stats"]
    _check(not any(v for source in (stats, market) for k, v in source.items() if k.endswith("_error"))
           and not stats.get("failed") and not stats.get("failed_info")
           and not market.get("local_history", {}).get("rejected"), "新批次未完整核对")
    for key in ("indexes", "sectors", "scan", "mood", "local_history"):
        _check(not prior.get(key) or market.get(key), "缺少既有数据分项")
    _check(saved.keys() <= windows.keys(), "历史切片缺失")
    if prior["day"] == market["day"]:
        rows = {r["code"]: r for r in market["rows"]}
        for r in prior["rows"]:
            _check(r["code"] in rows and all(rows[r["code"]].get(k) == r[k]
                   for k in ("opening", "high", "low", "close", "shares", "wan") if k in r), "同日原报冲突")
    for code, (raw, *_) in saved.items():
        current = windows[code][0]
        if current == raw:
            continue
        bars = {bar[0]: bar for bar in _RECORD.iter_unpack(current)}
        earlier = list(_RECORD.iter_unpack(raw))
        _check(earlier[-1][0] in bars and all(bars[b[0]] == b for b in earlier if b[0] in bars),
               "历史相邻窗口断档或原件冲突")


class Library:
    def __init__(self, path, build, supplement=None, journal=None):
        self.journal = journal
        self.supplement = supplement
        self.path, self.build = path, build
        self.lock = Lock()
        self.live = (None, None, {})
        self.version = self.failed = None

    def signature(self):
        digest = sha256(private_read(self.path))
        if self.supplement and self.supplement.exists():
            stat = self.supplement.lstat()
            digest.update(str((stat.st_ino, stat.st_ctime_ns, stat.st_size)).encode())
        from pathlib import Path
        study = Path(self.path).with_suffix(".boll.json")
        if study.exists():
            meta = study.lstat()
            digest.update(str(("boll", meta.st_ino, meta.st_ctime_ns, meta.st_size)).encode())
        return digest.hexdigest()

    def read(self):
        with self.lock:
            version = None
            try:
                version = self.signature()
                if version == self.version:
                    self.failed = None
                    return self.live
                _check(version != self.failed, "待重新发布")
                result = self.build(self.path, self.live[2])
                _check(self.signature() == version, "读取期间版本变化")
                if self.live[1] and self.live[1].get("cycle") and getattr(self.live[2],"topics",None):
                    incoming = getattr(result[2], "topics", None)
                    _check(incoming, "专题回退")
                    for day, batch in self.live[2].topics[0].items():
                        for kind, page in batch.items():
                            _check(incoming[0].get(day, {}).get(kind) == page,
                                   "专题缺页或已归档内容变化")
                validate(self.live, result)
                if self.journal and getattr(result[2],"topics",None):
                    try:
                        from .relay_journal import sync
                        from datetime import datetime, timezone
                        result[1]["relay_days"]=sync(self.journal,result[1],result[2],datetime.now(timezone.utc))
                    except (ValueError, OSError, TypeError, KeyError, IndexError, ArithmeticError, AttributeError):
                        result[1]["relay_archive_error"]=True
                for data in result[:2]:
                    if data is not None:
                        data["generation"] = version
                self.live, self.version, self.failed = result, version, None
                return self.live
            except (ValueError, OSError, TypeError, KeyError, ArithmeticError, IndexError, AttributeError, RecursionError):
                self.failed = version
                research, market, windows = self.live
                def stale(value):
                    return dict(value, stale=True) if value else {"error": True}
                return stale(research), stale(market), windows
