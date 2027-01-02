"""Isolated free observation slots under the existing scheduler lock."""
from datetime import datetime, time, timedelta
from hashlib import sha256
from tools.verify_daily import CHINA
from .collection_state import RequestPending, decode, private_read, runtime, _replace
from .facts import _canonical, _check, _fingerprint, _scheduled_closure, _utc, _CLOSURES
from .quote_rows import check_pricevol, read_hint, _STOCK
from .relay_journal import archive_path
from .research_watch import preferences
from .session import market_phase, phase_end


def scope(db, today):
    day = today - timedelta(days=1)
    while day.year in _CLOSURES and _scheduled_closure(day):
        day -= timedelta(days=1)
    codes = preferences(db)
    try:
        packet = decode(private_read(archive_path(db)))
        entries = packet["entries"]
        _check(_fingerprint(entries) == packet["digest"], "母榜摘要异常")
        codes += sorted(entries.get(day.isoformat(), {}).get("rows", {}))
    except FileNotFoundError:
        pass
    keys = dict.fromkeys(c[-2:] + ":stock:" + c[:6] for c in codes)
    return [k for k in keys if _STOCK.fullmatch(k)][:100]


def _read(reader, key, phase, ids, now):
    if key == "primary":
        body, at, raw = reader.request(key, "intraday", phase=phase, entity_id=ids)
        rows = {}
        for entity in ids:
            symbol = entity[-6:] + "." + entity[:2]
            if symbol in body:
                try:
                    rows[symbol] = check_pricevol(reader.plan["routes"][key], {symbol: body[symbol]}, entity=entity)
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
        _check(rows, "未返回可核价量")
    else:
        body, at, raw = reader.request(key, "intraday", phase=phase,
                                      _hint_deadline=min(phase_end(now), now+timedelta(seconds=4)))
        rows = read_hint("changedist", body, raw, at, reader.day)
    _check(market_phase(at) == phase, "跨阶段回执")
    return rows, at, raw


def _sample(db, reader, key, phase, ids, now, slot):
    state = reader.state.setdefault("observations", {})
    old = state.get(key, {})
    if old.get("slot", "") >= slot:
        return
    item = state[key] = dict(old, slot=slot, status="请求曾中断", attempt=_utc(now))
    reader.save()
    try:
        rows, at, raw = _read(reader, key, phase, ids, now)
    except RequestPending as exc:
        if not exc.limited:
            state[key] = old
        else:
            item["status"] = "限流"
    except TimeoutError:
        item["status"] = "超时"
    except ConnectionError:
        item["status"] = "连接失败或预算暂停"
    except (KeyError, ValueError, TypeError, ArithmeticError, RecursionError):
        item["status"] = "回执、时段或许可校验失败"
    else:
        file = runtime(db)/(db.name+"."+slot+"."+key)
        _check(not file.exists() and not file.is_symlink(), "原件已存在")
        _replace(file, raw)
        count = len(rows) if key == "primary" else 1
        item.update(status="部分返回" if key == "primary" and count < len(ids) else "已收观察原件",
                    received=_utc(at), count=count, elapsed_ms=int((at-now).total_seconds()*1000),
                    origin=sha256(raw).hexdigest())
        _replace(file.with_suffix(file.suffix+".json"), _canonical(dict(
            source=reader.plan["routes"][key]["source"], phase=phase, observed=rows,
            requested=ids if key=="primary" else [], receipt=item, signal=False)).encode())
    reader.save()


def cycle(db, reader):
    now = reader.checked_time().astimezone(CHINA)
    today = now.date()
    phase = market_phase(now)
    wake = datetime.combine(today+timedelta(days=1), time(), CHINA)
    state = "closed"
    if today.year in _CLOSURES and not _scheduled_closure(today) and phase != "收盘及盘后":
        wake = phase_end(now)
        state = "waiting"
        freeze = datetime.combine(today, time(9, 10), CHINA)
        if now < freeze:
            wake = freeze
        elif now < freeze+timedelta(minutes=5) and "observed_scope" not in reader.state:
            reader.state["observed_scope"] = dict(at=_utc(now), ids=scope(db, today), signal=False)
            reader.save()
        if phase not in ("午休", "盘前"):
            continuous = phase.endswith("连续竞价")
            if continuous:
                wake = min(wake, now+timedelta(seconds=15, milliseconds=100))
            ids = scope(db, today)
            stamp = now.strftime("%Y%m%d")
            if ids:
                slot = stamp + now.strftime("%H%M%S")
                if not continuous:
                    slot = stamp + now.strftime("%H") + ("%02d" % (now.minute//5*5)) + "00"
                _sample(db, reader, "primary", phase, ids, now, slot)
            later = reader.checked_time().astimezone(CHINA)
            if continuous and later+timedelta(seconds=5) < wake:
                _sample(db, reader, "breadth_hint", phase, [], later,
                        stamp+later.strftime("%H")+("%02d" % (later.minute//30*30)))
            item = reader.state.get("observations", {}).get("primary", {})
            state = "observed" if ids and item.get("status") == "已收观察原件" else "partial"
    return {"observation": dict(at=_utc(now), state=state, next=_utc(wake))}


def planned_open(plan, now):
    """Configuration preview, independent of worker liveness. Never a countdown."""
    local = now.astimezone(CHINA)
    start = datetime.fromisoformat(plan["valid_from"]).astimezone(CHINA)
    end = datetime.fromisoformat(plan["valid_until"]).astimezone(CHINA)
    day = max(local,start).date()
    while day.year in _CLOSURES and day<=end.date():
        freeze = datetime.combine(day,time(9,10),CHINA)
        if not _scheduled_closure(day) and max(start,local)<=freeze and freeze+timedelta(minutes=20)<end:
            return dict(scope=freeze.isoformat(), auction=(freeze+timedelta(minutes=5)).isoformat(),
                        focus=(freeze+timedelta(minutes=20)).isoformat())
        day += timedelta(days=1)
    return None


def health(db):
    from .collection import validate
    try:
        plan = decode(private_read(db.parent/"collection.json"))
        validate(plan)
        if not plan.get("observation_only"):
            return {}
        saved = {}
        path = runtime(db, create=False)/(db.name+".collection")
        if path.exists():
            packet = decode(private_read(path))
            saved = packet["state"]
            _check(packet["digest"] == _fingerprint(saved) and saved["config"] == _fingerprint(plan), "摘要异常")
        result = {"planned_open":planned_open(plan,datetime.now(CHINA))}
        for key, route in plan["routes"].items():
            item = saved.get("observations", {}).get(key, {})
            used = saved.get("budgets", {}).get(route["upstream"], {})
            result[key] = {k:item.get(k) for k in ("status","received","elapsed_ms","count","attempt")}
            result[key].update(limit=route["daily_limit"], used=used.get("count",0), day=saved.get("day"),
                               paused=bool(used.get("paused")), retry=used.get("retry_at"))
        return result
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {}
