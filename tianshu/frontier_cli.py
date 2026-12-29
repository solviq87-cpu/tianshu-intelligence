"""Build a new, private research model from an explicitly licensed time window."""

from contextlib import closing
from datetime import date, datetime, timezone
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from contracts.observation import parse_timestamp
from tools.verify_daily import normalized_id
from .archive import _checked_runs, _utc
from .frontier import _AXES, _check
from .frontier_training import train_frontier
from .pipeline import _canonical, _fingerprint
from .storage import layout


def _now():
    return datetime.now(timezone.utc)


def _permission(grant, now):
    fields = {"mode", "start_date", "end_date", "targets", "authorization_refs", "training_permitted",
              "local_analysis_and_archive", "training_ref", "evidence_ref", "valid_until"}
    _check(isinstance(grant, dict) and grant.keys() == fields
           and grant["mode"] in ("daily", "historical")
           and grant["training_permitted"] is True and grant["local_analysis_and_archive"] is True
           and parse_timestamp(grant["valid_until"]) > now, "缺有效的模型训练、分析及留档许可")
    normalized_id(grant["training_ref"])
    normalized_id(grant["evidence_ref"])
    refs, targets = grant["authorization_refs"], grant["targets"]
    _check(isinstance(refs, list) and refs and len({normalized_id(x) for x in refs}) == len(refs),
           "缺训练批次授权索引或索引重复")
    _check(isinstance(targets, list) and targets and all(isinstance(t, str) and t in _AXES for t in targets)
           and len(set(targets)) == len(targets), "训练目标不符")
    start, end = grant["start_date"], grant["end_date"]
    _check(all(isinstance(k, str) and date.fromisoformat(k).isoformat() == k for k in (start, end))
           and start < end, "训练窗口须为明确的交易日起止日期")


def _selected(db, grant, inputs):
    start, end = grant["start_date"], grant["end_date"]
    allowed = set(grant["authorization_refs"])
    used = set()
    with closing(sqlite3.connect(db.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("BEGIN")
        layout(con)
        for key, in con.execute("""SELECT id FROM runs WHERE mode=? AND trade_date BETWEEN ? AND ?
                                   ORDER BY trade_date, id""", (grant["mode"], start, end)):
            run, = _checked_runs(con, key)
            ref = run["authorization_ref"]
            _check(ref in allowed, "训练授权不覆盖整个所选窗口")
            used.add(ref)
            inputs.append(dict(trade_date=run["trade_date"], batch_id=run["batch_id"], authorization_ref=ref,
                               digest=_fingerprint([row["snapshot_id"] for row in run["rows"]])))
            yield run
    _check(inputs and inputs[0]["trade_date"] == start and inputs[-1]["trade_date"] == end
           and used == allowed, "训练窗口起止或授权索引与留档不一致")


def write_models(db, grant, destination):
    """Do not backdate a training run, replace a receipt or enable a result."""
    started = _now()
    _permission(grant, started)
    _check(not destination.exists() and not destination.is_symlink(), "训练结果仅能写入新文件")
    inputs = []
    try:
        models = train_frontier(_selected(db, grant, inputs), trained_at=_utc(started),
                                training_ref=grant["training_ref"], targets=grant["targets"])
    except (KeyError, TypeError, sqlite3.Error) as exc:
        raise ValueError("所选留档缺少已核对的原始训练记录") from exc
    finished = _now()
    _check(finished >= started, "训练过程中本机时钟回退")
    _permission(grant, finished)
    for model in models.values():
        model["trained_at"] = _utc(finished)
    data = _canonical(dict(permission=grant, inputs=inputs, models=models))
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as folder:
        tmp = Path(folder) / "model"
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        ready = _now()
        _check(ready >= finished, "写出训练结果时本机时钟回退")
        _permission(grant, ready)
        os.link(tmp, destination)
    return len(inputs), len(models)
