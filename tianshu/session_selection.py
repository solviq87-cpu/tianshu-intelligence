"""Freeze opening and continuous-auction candidates at receipt, without closing inputs.

The original opening-strength calculation is one input to later resonance.
Neither leaderboard establishes independent triggers, complete risk or eligibility.
"""

from decimal import Decimal

from contracts.observation import parse_timestamp
from .facts import _canonical, _check, _fingerprint, _utc
from .auction import _Missing, _ordered, opening_ranking
from .daily_patterns import _count
from .momentum import momentum_ranking
from .pool_archive import _POOL_VERSION, _exists as has_bars, prior_bars
from .session import market_phase, validate_screen as validate_screen
from .session_receipt import _read_screen, _screens_exist, reconcile_screen as reconcile_screen

_NAMES = {"opening": "开盘强势", "momentum": "盘中动量"}


class _Prior:
    """Read only the names that require an adjustment, verifying each source batch once."""

    def __init__(self, con, p, rows):
        self.con, self.rows, self.sources = con, rows, {}
        self.limit = 1 if p["kind"] == "opening" else 59
        self.run = dict(mode="daily" if p["mode"] == "intraday" else p["mode"],
                        trade_date=p["trade_date"], as_of=p["captured_at"])
        self.has_data = has_bars(con)

    def get(self, key, default=None):
        if not self.has_data:
            return default
        return prior_bars(self.con, self.run, self.rows[key], limit=self.limit, sources=self.sources)


def _rank(con, p, permit, view, rows, filters):
    at = parse_timestamp(p["captured_at"])
    roster = view["coverage"]["market"]
    if (not roster or not roster["valid"] or roster["absent"] or roster["outside"]
            or roster["total"] != len(rows) or _count(p["universe_count"]) != len(rows)
            or _count(p["observed_count"]) != len(rows)):
        raise _Missing("缺同刻独立完整名册或原扫描覆盖未核齐")
    for k in ("calendar", "master", "market_roster"):
        if parse_timestamp(permit[k]["known_at"]) > at:
            raise _Missing("筛选时日历或名册尚不可知")
    histories = _Prior(con, p, rows)
    if p["kind"] == "opening":
        return opening_ranking(p, rows, histories)
    # Bind each aggregate quote to an actual receipt. A later tick cannot
    # inherit the speed, funds or ranking attached to a previous price.
    quotes = []
    for raw in _ordered(p["quotes"], rows.keys()):
        item = dict(raw)
        key = item["entity_id"]
        row = rows[key]
        if (not row["price"] or row.get("kind") != "trade"
                or parse_timestamp(row["source_time"]) != parse_timestamp(item["source_time"])):
            raise _Missing("未核齐同股同刻实报成交，不能借用其他时刻报价")
        _check(item.pop("observation_id") == row["observation_id"]
               and parse_timestamp(item["received_time"]) == parse_timestamp(row["received_time"]),
               "动量行情未对应原成交回包")
        matched = row["auction"].get("matched")
        if matched:
            _check(item["open_cny"] in (None, Decimal(matched["price"])), "动量开盘价与实际撮合冲突")
        upper = permit["master"]["securities"][key].get("limit_up_cny")
        _check(upper is None or item["upper_limit_cny"] in (None, upper), "盘中涨停价与当日名册冲突")
        quotes.append(item)
    data = dict(p, quotes=dict(count=len(quotes), items=quotes))
    ranked, _ = momentum_ranking(data, rows, rows, histories, filters)
    return [(row["entity_id"], reasons) for row, reasons in ranked]


def _key(snapshot):
    packet = snapshot["screen"]["payload"]
    return (snapshot["mode"], snapshot["trade_date"], snapshot["batch_id"], _utc(snapshot["as_of"]),
            packet["kind"], _utc(packet["captured_at"]))


def _freeze(con, snapshot, permit, view, now):
    p = snapshot["screen"]["payload"]
    kind, stamp = p["kind"], p["captured_at"]
    phase = market_phase(parse_timestamp(stamp))
    instant = now if view["mode"] == "intraday" else parse_timestamp(view["as_of"])
    label = _NAMES[kind]
    if kind == "momentum":
        board = {"all": "原全板", "main": "主板", "gem": "创业板"}[p["board"]]
        label += f" · {board}前 {p['max_items']}"
    frozen = dict(name=label, phase=phase, captured_at=stamp, checked_at=instant.isoformat(),
                  valid_until=p["valid_until"], version=_POOL_VERSION, count=None, entries=[], filters={})
    rows = {r["entity_id"]: dict(r, signal_id=r["entity_id"]) for r in view["rows"]}
    filters = []
    try:
        ranked = _rank(con, p, permit, view, rows, filters)
        for rank, (key, why) in enumerate(ranked, 1):
            row = rows[key]
            receipt = row["auction"]["matched"] if kind == "opening" else row
            frozen["entries"].append(dict(entity_id=key, rank=rank, reasons=why,
                                          timely=bool(row["timely"] and row["observation_id"] == receipt["observation_id"]),
                                          **{k: receipt[k] for k in ("observation_id", "price", "source",
                                                                     "source_time", "received_time")}))
        frozen["count"] = len(ranked)
    except _Missing as gap:
        frozen["gap"] = str(gap)
    for result in filters:
        frozen["filters"][result["signal_id"]] = {k: result[k] for k in ("hit", "reasons")}
    return frozen


def capture_screen(con, snapshot, permit, view, now, digest):
    con.execute("""CREATE TABLE IF NOT EXISTS session_screens(
        mode TEXT, trade_date TEXT, batch_id TEXT, as_of TEXT, kind TEXT, captured_at TEXT,
        frozen TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(mode,trade_date,batch_id,as_of),
        UNIQUE(mode,trade_date,batch_id,kind,captured_at),
        FOREIGN KEY(mode,trade_date,batch_id,as_of) REFERENCES captures(mode,trade_date,batch_id,as_of))""")
    key = _key(snapshot)
    previous = con.execute("""SELECT max(captured_at) FROM session_screens
        WHERE mode=? AND trade_date=? AND batch_id=? AND kind=?""", (*key[:3], key[4])).fetchone()[0]
    _check(not previous or previous < key[5], "已留存相同或更新的筛选，不得重放、回填或覆盖")
    try:
        result = _freeze(con, snapshot, permit, view, now)
    except (KeyError, TypeError, AttributeError, ArithmeticError, OverflowError, RecursionError) as exc:
        raise ValueError("盘中筛选证据格式不符") from exc
    frozen = _canonical(result)
    con.execute("INSERT INTO session_screens VALUES(?,?,?,?,?,?,?,?)",
                (*key, frozen, _fingerprint([*key, digest, frozen])))


def check_screens(con, decode):
    present = _screens_exist(con)
    for record in con.execute("SELECT * FROM captures"):
        snapshot, _ = decode(record)
        screen = None
        if present:
            screen = con.execute("""SELECT * FROM session_screens WHERE
                mode=? AND trade_date=? AND batch_id=? AND as_of=?""", record[:4]).fetchone()
        _check(bool(screen) == ("screen" in snapshot), "筛选留档与原观测不成对")
        if screen:
            _check(screen[:6] == _key(snapshot), "筛选未对应原批")
            _read_screen(screen[:6], record[4], *screen[6:])


def _holds(con, view, now):
    if view["mode"] != "intraday":
        return {}
    from .events import events_for_connection
    holds = {}
    for event in events_for_connection(con, now, False):
        if (event["mode"] == "daily" and event["current"] and event["hold"]
                and event["trade_date"] <= view["trade_date"] and parse_timestamp(event["known_at"]) <= now):
            if holds.get(event["entity_id"]) != "block":
                holds[event["entity_id"]] = event["hold"]
    return holds


def _condition(view, row, screen, entry, hold, now):
    if hold == "block" or row["status"] in ("暂停", "风险拦截"):
        return "风险拦截"
    if row["status"] == "冲突":
        return "报价冲突"
    if hold:
        return "事件待核"
    if screen["count"] is None:
        return "证据待补"
    if not entry:
        return "已退出本榜"
    if view["mode"] != "intraday":
        return "回放观察"
    if view["phase"] != screen["phase"] or now >= parse_timestamp(screen["valid_until"]):
        return "窗口已结束"
    if row.get("observation_id") != entry["observation_id"]:
        return "报价已变，待重新筛选"
    market = view["coverage"]["market"]
    if not market or not market["valid"] or market["absent"] or market["outside"]:
        return "名册待核"
    if not (row["timely"] and entry["timely"]):
        return "报价时效待核"
    if row["reasons"]:
        return "风险待核"
    return "原报价仍及时，资格待核"


def apply_screens(con, view, now):
    """Project immutable hits and their first prices. Never recalculate a score on read."""
    # A code-level hold also applies without a screen or hit. Keep the quote
    # status and price independent for valuation, even if the name has changed.
    holds = _holds(con, view, now)
    for row in view["rows"]:
        if hold := holds.get(row["entity_id"]):
            row["event_hold"] = hold
    if not _screens_exist(con):
        return
    scope = view["mode"], view["trade_date"], view["batch_id"]
    groups = {}
    for record in con.execute("""SELECT s.*,c.digest FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=?
            AND s.batch_id=? AND s.as_of<=? ORDER BY s.as_of""", (*scope, _utc(view["as_of"]))):
        item = _read_screen(record[:6], record[8], *record[6:8])
        if parse_timestamp(item["checked_at"]) > now:
            continue
        first = groups.setdefault((item["name"], item["phase"], item["version"]), {})
        first["latest"] = item
        hits = first.setdefault("first", {})
        for entry in item["entries"]:
            hits.setdefault(entry["entity_id"], (item["captured_at"], entry))
    if not groups:
        return
    rows = {r["entity_id"]: r for r in view["rows"]}
    view["screens"] = []
    for group in groups.values():
        latest = group["latest"]
        current = {e["entity_id"]: e for e in latest["entries"]}
        summary = {k: v for k, v in latest.items() if k not in ("filters", "entries")}
        summary["order"] = list(current)
        view["screens"].append(summary)
        for key, decision in latest["filters"].items():
            if key not in current:
                rows[key].setdefault("prefilters", []).append(dict(name=latest["name"], phase=latest["phase"],
                                                                  reasons=decision["reasons"]))
        for key, (at, original) in group["first"].items():
            row, entry = rows[key], current.get(key)
            state = _condition(view, row, latest, entry, holds.get(key), now)
            row.setdefault("screens", []).append(dict(
                name=latest["name"], phase=latest["phase"], version=latest["version"], state=state, formal=False,
                first_at=at, first_price=original["price"], first_rank=original["rank"],
                first_reasons=original["reasons"], latest_at=latest["captured_at"],
                rank=entry["rank"] if entry else None, reasons=entry["reasons"] if entry else []))
