"""Optional post-close report, using only locally approved research parameters."""
from datetime import time

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .journal import _checked_runs, _utc
from .evaluation import _settings
from .operations import _read, writer
from .outcomes import _calendar, _conditions, _date, _fees, calendar_conflict
from .facts import _check, _simulated_source
from .pool_archive import require_close_pools
from .review import _records
from .study import _authorize, save_study


def _settings_and_grant(reader, now):
    plan, day = reader.plan, reader.day
    options, route = plan["study"], plan["routes"]["study"]
    grant, horizons = options["grant"], options["horizons"]
    _check(options.keys() == {"start_date", "horizons", "costs", "evaluation", "grant"}
           and isinstance(horizons, list) and horizons and all(type(h) is int and h > 0 for h in horizons)
           and len(set(horizons)) == len(horizons), "研究设置或交易日窗口不完整")
    _settings(options)
    _fees(options["costs"])
    local = now.astimezone(CHINA)
    _check(grant.keys() == {"mode", "start_date", "through_date", "sources", "valid_until",
                            "local_analysis_and_archive", "evidence_ref"}
           and grant["mode"] == "daily" and grant["local_analysis_and_archive"] is True
           and normalized_id(grant["evidence_ref"]) and parse_timestamp(grant["valid_until"]) > now
           and local.date() == _date(day) and local.time() >= time(15)
           and _date(grant["start_date"]) <= _date(options["start_date"]) <= _date(day) <= _date(grant["through_date"])
           and isinstance(grant["sources"], list)
           and {route["source"], route["upstream"]} <= set(grant["sources"]) & set(plan["sources"])
           and not any(_simulated_source(s) for s in grant["sources"]),
           "未核准本次学习日报的范围、来源或留档期限")
    settings = {k: v for k, v in options.items() if k != "grant"}
    return dict(settings, mode="daily", end_date=day), grant


def _closed_at(reader, db, now):
    """Verify the native decision and review even when a scheduler job is marked done."""
    day, plan = reader.day, reader.plan
    receipts = reader.state["receipts"]
    decision = max(parse_timestamp(receipts[k]["at"]) for k in ("context", "daily", "reference"))
    scope = ("daily", day, plan["batch_id"])
    with _read(db) as con:
        match = con.execute("SELECT id FROM runs WHERE mode=? AND trade_date=? AND batch_id=?", scope).fetchone()
        _check(match, "本批尚未冻结日线")
        run, = _checked_runs(con, match[0])
        require_close_pools(con, match[0], run)
        review = dict(_records(con, match[0])).get(scope)
        _check(run["authorization_ref"] == plan["evidence_ref"] and parse_timestamp(run["as_of"]) == decision
               and review and review["state"] == "已冻结", "未匹配当日自动收盘原判与复盘")
        captured = parse_timestamp(review["captured_at"])
        _check(decision <= captured <= now, "当日复盘时刻不符")
        observed = con.execute("""SELECT DISTINCT trade_date FROM runs WHERE mode='daily'
            AND trade_date BETWEEN ? AND ? AND as_of<=?""", (plan["study"]["start_date"], day, _utc(now)))
        return captured, {date for date, in observed}


def collect_study(reader, db, required_bytes):
    """Read only calendar and execution evidence. Never propose or promote a model."""
    start = reader.checked_time()
    settings, grant = _settings_and_grant(reader, start)
    closed, observed = _closed_at(reader, db, start)
    route = reader.plan["routes"]["study"]

    def verify(data, received):
        _check(data.keys() == {"trade_date", "batch_id", "source", "upstream", "calendar", "conditions"}
               and data["trade_date"] == reader.day and data["batch_id"] == reader.plan["batch_id"]
               and all(data[k] == route[k] for k in ("source", "upstream"))
               and closed <= received <= reader.checked_time(), "学习依据与当日收盘批次或到件时刻不符")
        spec = dict(settings, calendar=data["calendar"], conditions=data["conditions"])
        _authorize(spec, grant, received)
        _, _, opened, days = _calendar(spec["calendar"], received)
        _check(min(days) == settings["start_date"] and max(spec["calendar"]["days"]) == reader.day
               and reader.day in opened and {spec["calendar"]["source"], *(c["source"] for c in spec["conditions"])}
               <= set(reader.plan["sources"]), "研究日历范围或实际来源不符")
        # Reject before Reader.once retains this response for every retry.
        _check(not calendar_conflict(spec, observed), "研究日历休市日与冻结交易日冲突")
        _conditions(spec["conditions"], set(opened), received)
        return spec, received

    spec, received = reader.once("study", verify)
    with writer(db, required_bytes=required_bytes):
        now = reader.checked_time()
        _check(now >= max(start, received), "研究时钟回拨")

        def check_commit():
            _check(now <= reader.checked_time() < parse_timestamp(grant["valid_until"]),
                   "学习日报写入前时钟回拨或研究许可已失效")

        _, added, counts = save_study(db, spec, grant, now, before_commit=check_commit)
    return dict(state="new" if added else "complete", total=counts["total"],
                mature=counts["mature"], simulated=counts["simulated"])
