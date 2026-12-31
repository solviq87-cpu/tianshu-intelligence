"""Read and verify frozen intraday receipts without invoking any writer or scheduler."""

from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _reject_constant, _unique_object
from .facts import _canonical, _check, _fingerprint, _utc
from .session import RISK_STOP_REASONS, _SCREEN_FIELDS, _source, analyze_session, market_phase
from .session_proof import screen_risks


def _verify_bytes(record):
    digest, frozen = record[4:]
    # Every writer hashes the exact canonical text it stores. Verify all
    # original bytes (including number spelling) before decoding anything.
    _check(isinstance(frozen, str) and sha256(frozen.encode()).hexdigest() == digest,
           "盘中留档索引或原件摘要不符")


def _decode(record):
    _verify_bytes(record)
    return _parse_capture(record[:4], record[5])


def _parse_capture(index, frozen):
    data, permit = json.loads(frozen, parse_float=Decimal, parse_constant=_reject_constant,
                              object_pairs_hook=_unique_object)
    _check((data["mode"], data["trade_date"], data["batch_id"], _utc(data["as_of"])) ==
           index, "盘中留档索引或原件摘要不符")
    return data, permit


def _encode(snapshot, permit, rows):
    def field(key):
        return "[" + rows + "]" if key == "observations" else _canonical(snapshot[key])

    body = ",".join(_canonical(k) + ":" + field(k) for k in sorted(snapshot))
    return "[{" + body + "}," + _canonical(permit) + "]"


def _encoded(packet, receipts):
    saved, _, _, raw = receipts[id(packet)]
    _check(saved is packet, "行情原件与已核验内容不符")
    return raw


def _freeze(snapshot, permit, receipts):
    """Reuse the exact canonical strings just verified for this live append."""
    return _encode(snapshot, permit, ",".join(_encoded(p, receipts) for p in snapshot["observations"]))


class _Resume:
    """Keep one private, verified capture for one scheduler or local viewer.

    It never holds a decision. The SQLite record, clock, permit, current roster,
    signal and risk state are checked on every cycle, including a cache hit.
    """
    def __init__(self):
        self.index = self.stocks = self.grouped = self.originals = None
        self.receipts, self.timelines = {}, {}

    def read(self, record, *, viewer=False):
        if record[:5] == self.index:
            _verify_bytes(record)
        elif not (viewer and self._extend(record)):
            self.snapshot, self.permit = _decode(record)
            self.index = record[:5]
            self.stocks = self.grouped = self.originals = None
            self.receipts.clear()
            self.timelines.clear()
        return self.snapshot, self.permit

    def _extend(self, record):
        """An independent viewer may reuse only an exact canonical prefix.

        Verify the entire new database value first. The shorter JSON is a
        parsing shortcut only. Rebuild the full record with the *previous*
        permit and packets and compare every byte before accepting the join.
        """
        if (not self.index or record[:3] != self.index[:3] or record[3] <= self.index[3]
                or not self.grouped or self.grouped.packets is not self.snapshot["observations"]):
            return False
        _verify_bytes(record)
        raw = record[5]
        marker = ',"observations":['
        offset = raw.find(marker)
        if offset < 0 or not self.grouped.packets:
            return False
        prefix = ",".join(_encoded(p, self.receipts) for p in self.grouped.packets)
        begin = offset + len(marker)
        end = begin + len(prefix)
        if not raw.startswith(prefix, begin) or raw[end:end+1] not in (",", "]"):
            return False
        if raw[end] == ",":
            end += 1
        data, _ = _parse_capture(record[:4], raw[:begin] + raw[end:])
        new = data["observations"]
        if not isinstance(new, list):
            return False
        joined = prefix + ("," + ",".join(map(_canonical, new)) if new else "")
        if _encode(data, self.permit, joined) != raw:
            return False
        data["observations"] = self.grouped.packets + new
        self.snapshot, self.index = data, record[:5]
        return True

    def appended(self, snapshot, digest):
        self.snapshot = snapshot
        self.index = (*self.index[:3], _utc(snapshot["as_of"]), digest)

    def discard_trials(self):
        # A rejected or timed-out trial must not keep growing this cache.
        packets = self.snapshot["observations"]
        if len(self.receipts) > len(packets):
            self.receipts = {id(p): self.receipts[id(p)] for p in packets if id(p) in self.receipts}


def _screens_exist(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_screens'").fetchone()


def _read_screen(key, digest, frozen, proof):
    _check(frozen and proof == _fingerprint([*key, digest, frozen]), "盘中筛选留档缺失或与原回包不符")
    return json.loads(frozen)


def _latest_screen(con, p, cutoff=None):
    """A clearance that was checked later must not release an earlier stop."""
    if not _screens_exist(con):
        return {}
    for previous in con.execute("""SELECT s.*,c.digest FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=?
            AND (? IS NULL OR s.as_of<=?) ORDER BY s.as_of DESC,s.rowid DESC""",
            (p["mode"], p["trade_date"], cutoff, cutoff)):
        earlier = _read_screen(previous[:6], previous[8], *previous[6:8])
        if cutoff is None or _utc(earlier["checked_at"]) <= cutoff:
            return earlier
    return {}


def _risk_history(con, p, cutoff=None):
    """Share the latest carried vetoes with the scheduler as well as the next screen."""
    earlier = _latest_screen(con, p, cutoff)
    return earlier.get("risk_stops", {}), earlier.get("risk_gaps", {})


def unresolved_stops(con, view, now):
    """Keep an unresolved veto without borrowing another batch's ranking or prices."""
    mode, day = view["mode"], view["trade_date"]
    scope = dict(mode="intraday" if mode == "daily" else mode, trade_date=day)
    latest = _latest_screen(con, scope, _utc(now))
    result = {}
    for key, (known, source) in latest.get("risk_stops", {}).items():
        reasons = latest.get("veto", {}).get(key) or ["既有硬风险缺后续实报与更新依据"]
        _check(set(reasons) <= RISK_STOP_REASONS, "盘中硬风险原因与原规则不符")
        result[key] = dict(trade_date=day, entity_id=key, known_at=known,
                           source_time=source, checked_at=latest["checked_at"], reasons=reasons)
    return result


def _opening_scope(permit):
    """Calendar phase and later publication times may change, rights and membership may not."""
    roster = permit["market_roster"]
    return _fingerprint(dict(
        permit, sources=sorted(permit["sources"]),
        calendar={k: v for k, v in permit["calendar"].items() if k not in ("known_at", "phase")},
        master={k: v for k, v in permit["master"].items() if k != "known_at"},
        market_roster={k: roster[k] for k in ("source", "upstream", "scope")}
        | {"entities": sorted(roster["entities"])}))


def opening_checkpoint(con, p, permit, rows, quotes, frozen, anchor):
    """The first continuous scan can follow one proven local opening, never just a leaderboard."""
    from .auction import _Missing
    from .market import check_exact_amount

    scope = _opening_scope(permit)
    matches = {k: row["auction"]["matched"]["observation_id"] for k, row in rows.items()
               if row["auction"].get("matched")}
    receipts = con.execute("""SELECT batch_id,digest FROM session_screens
            WHERE mode=? AND trade_date=? AND kind='opening' LIMIT 2""", (p["mode"], p["trade_date"])).fetchall()
    if len(receipts) != 1 or receipts[0][0] != p["batch_id"]:
        raise _Missing("前哨缺唯一同批开盘撮合原件")
    if anchor:
        if (anchor["receipt"] != receipts[0][1] or anchor["scope"] != scope
                or anchor["matches"] != _fingerprint(matches)):
            raise _Missing("前哨接续的授权、名册或开盘撮合原件已变化")
        return anchor
    record = con.execute("""SELECT s.*,c.digest,c.frozen FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=? AND s.batch_id=?
            AND s.kind='opening'""", (p["mode"], p["trade_date"], p["batch_id"])).fetchone()
    _check(record, "前哨开盘留存缺原始回包")
    earlier = _read_screen(record[:6], record[8], *record[6:8])
    checked = parse_timestamp(earlier["checked_at"])
    if (earlier["count"] is None or earlier["version"] != frozen["version"] or not earlier.get("scan_end")
            or not parse_timestamp(earlier["captured_at"]) <= checked < parse_timestamp(earlier["scan_end"])
            or market_phase(checked) != "开盘撮合" or checked >= parse_timestamp(p["captured_at"])
            or parse_timestamp(frozen["checked_at"]) >= parse_timestamp(p["valid_until"])
            or any(not row.get("quote_timely") for row in rows.values())):
        raise _Missing("前哨缺完整、校时有效且先于首帧的开盘撮合与盘中实报")
    original, rights = _decode((*record[:4], *record[8:]))
    if _opening_scope(rights) != scope:
        raise _Missing("前哨与开盘撮合授权或名册不一致")
    opening = original["screen"]["payload"]
    _check(opening["kind"] == "opening" and opening["captured_at"] == earlier["captured_at"]
           and record[5] == _utc(opening["captured_at"]), "前哨开盘原件与留存时点冲突")
    by_key = {q["entity_id"]: q for q in quotes}
    for item in opening["opening"]["items"]:
        key = item["entity_id"]
        stock = permit["master"]["securities"][key]
        if matches.get(key) != item["observation_id"] or not all(
                stock.get(k) for k in ("limit_up_cny", "limit_down_cny")):
            raise _Missing("前哨缺同股开盘撮合或当日上下限价依据")
        q = by_key[key]
        # Remove known opening shares and yuan. Keep one open tick as
        # the OHLC witness only when the later trade is at another price.
        # A same-price continuous print still needs its own traded share.
        witness = int(q["price_cny"] != q["open_cny"])
        check_exact_amount((q[k] for k in ("open_cny", "high_cny", "low_cny", "price_cny")),
                           q["volume_shares"] - item["volume_shares"] + witness,
                           Fraction(q["amount_cny"]) - Fraction(item["amount_cny"]) + witness * Fraction(q["open_cny"]))
    return dict(scope=scope, matches=_fingerprint(matches), receipt=record[7], screen=_fingerprint(earlier))


def _check_increment(previous, current, prints):
    """Exact shares and yuan from two scans. Never infer counts from display lots."""
    shares = current["volume_shares"] - previous["volume_shares"]
    cash = Fraction(current["amount_cny"]) - Fraction(previous["amount_cny"])
    low, high = current["low_cny"], current["high_cny"]
    last = previous["price_cny"]
    required = []
    # A same-price refresh need not be a new trade. Returning to the original
    # price after a witnessed dip does require another traded share.
    for stamp in sorted(prints):
        price = prints[stamp]
        _check(low <= price <= high, "盘中实报成交超出本次累计高低价")
        if price != last:
            required.append(price)
            last = price
    if last != current["price_cny"] or (shares and not required):
        required.append(current["price_cny"])
    for k in ("low_cny", "high_cny"):
        if current[k] != previous[k] and current[k] not in required:
            required.append(current[k])
    remaining = shares - len(required)
    residual = cash - sum(map(Fraction, required))
    _check(remaining >= 0 and Fraction(low) * remaining <= residual <= Fraction(high) * remaining,
           "盘中成交增量与已核成交价、精确股数或金额不符")


def check_aggregates(con, p, quotes, observations):
    """Momentum and preseal consume the same tape, including after a restart."""
    if p["mode"] != "intraday":
        return
    records = con.execute("""SELECT s.*,c.digest,c.frozen FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=? AND s.batch_id=?
            AND s.kind IN ('momentum','preseal') ORDER BY s.as_of DESC""",
            (p["mode"], p["trade_date"], p["batch_id"]))
    for record in records:
        if _read_screen(record[:6], record[8], *record[6:8])["count"] is None:
            continue
        original, _ = _decode((*record[:4], *record[8:]))
        old = {q["entity_id"]: q for q in original["screen"]["payload"]["quotes"]["items"]}
        intervals = {}
        for item in quotes:
            q = old.get(item["entity_id"])
            if not q:
                continue
            before, current = parse_timestamp(q["source_time"]), parse_timestamp(item["source_time"])
            same = ("price_cny", "high_cny", "low_cny", "volume_shares", "amount_cny",
                    "seal_shares", "turnover_pct", "main_pct", "main_net_cny", "speed_pct", "float_cap_cny")
            _check(before <= current and q["open_cny"] == item["open_cny"]
                   and q["upper_limit_cny"] == item["upper_limit_cny"]
                   and q["high_cny"] <= item["high_cny"] and q["low_cny"] >= item["low_cny"]
                   and q["amount_cny"] <= item["amount_cny"] and q["volume_shares"] <= item["volume_shares"]
                   and (before < current or all(q[k] == item[k] for k in same)),
                   "盘中累计量价倒退或同股同刻原件冲突")
            if before < current:
                intervals[item["entity_id"]] = before, current, q, item, {}
        if not intervals:
            return
        for packet in observations:
            payload = packet["payload"]
            interval = intervals.get(packet["entity_id"])
            if not interval or not payload or payload["kind"] != "trade" or packet["quality"] != "available":
                continue
            before, current, _, _, prints = interval
            stamp = parse_timestamp(packet["source_time"])
            if (before < stamp < current
                    and parse_timestamp(packet["received_time"]) < parse_timestamp(payload["valid_until"])):
                price = payload["price_cny_unadjusted"]
                _check(prints.setdefault(stamp, price) == price,
                       "同股同刻成交价冲突，无法核对盘中增量")
        for _, _, q, item, prints in intervals.values():
            _check_increment(q, item, prints)
        break


def reconcile_preseal(con, run, packet, *, available):
    """A close may not discard, change, or backfill the live prefix of a cold scan."""
    if not _screens_exist(con) or run["mode"] != "daily":
        return ()
    scope = run["trade_date"], run["batch_id"], _utc(run["as_of"])
    if not available:
        # Do not read expired originals. Their existence prevents a substitute
        # history from being promoted as a new independent cold start.
        existing = con.execute("""SELECT 1 FROM session_screens WHERE mode='intraday' AND trade_date=?
                AND batch_id=? AND as_of<=? AND kind='preseal' LIMIT 1""", scope).fetchone()
        return None if existing else ()
    records = con.execute("""SELECT s.*,c.digest,c.frozen FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode='intraday' AND s.trade_date=?
            AND s.batch_id=? AND s.as_of<=? AND s.kind='preseal' ORDER BY s.as_of""",
            scope)
    from .preseal import _Missing, _segments
    shots = origin = None
    verified = []
    for index, record in enumerate(records):
        screen = _read_screen(record[:6], record[8], *record[6:8])
        if _utc(screen["checked_at"]) > _utc(run["as_of"]) or screen["count"] is None:
            return None
        if shots is None:
            _check("snapshots" in packet["payload"], "不可用事件归档替换本机前哨快照")
            try:
                start, shots = _segments(run, packet["payload"]["snapshots"])
            except _Missing:
                return ()
            origin = screen.get("preseal_opening")
            _check(start == ("cold-open" if origin else "cold-continuous"), "前哨冷启动依据与盘中留存不符")
        original, _ = _decode((*record[:4], *record[8:]))
        p = original["screen"]["payload"]
        _check(screen.get("preseal_opening") == origin
               and p["start"] == ("continue" if origin or index else "cold-continuous"),
               "前哨开盘依据或接续次序与盘中留存不符")
        for quote in p["quotes"]["items"]:
            quote.pop("observation_id")
        _check(index < len(shots) and shots[index] == dict(captured_at=p["captured_at"], quotes=p["quotes"]),
               "前哨收盘快照与原盘中时点或量价不符")
        verified.append(dict(at=p["captured_at"], checked_at=screen["checked_at"],
                             events=screen["preseal_events"], opening=origin,
                             veto=screen.get("veto", {}), entries=screen["entries"]))
    _check(shots is None or len(verified) == len(shots), "不可在本机前哨留档之后追加未验证的快照")
    return tuple(verified)


def reconcile_screen(con, session, packet, kind, cutoff):
    """Require a matching close receipt to agree with the original scan."""
    if not session or not _screens_exist(con):
        return None
    data = packet["payload"]
    mode = "intraday" if session["mode"] == "daily" else session["mode"]
    record = con.execute("""SELECT s.*,c.digest,c.frozen FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=? AND s.batch_id=?
            AND s.as_of<=? AND s.kind=? AND s.captured_at=?""",
            (mode, session["trade_date"], session["batch_id"], _utc(session["as_of"]),
             kind, _utc(parse_timestamp(data["captured_at"])))).fetchone()
    if not record:
        return None
    screen = _read_screen(record[:6], record[8], *record[6:8])
    _check(_utc(screen["checked_at"]) <= _utc(cutoff), "原筛选在收盘判定时尚未留存")
    original, _ = _decode((*record[:4], *record[8:]))
    p = original["screen"]["payload"]
    if kind == "momentum" and p["quotes"]:
        for quote in p["quotes"]["items"]:
            quote.pop("observation_id", None)
    _check(all(data[k] == p[k] for k in _SCREEN_FIELDS[kind] | {"universe_count", "observed_count"}),
           "盘中筛选与收盘同刻对账原件不符")
    return screen


def _refresh_state(con, scope):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='local_refresh'").fetchone():
        return None, None
    record = con.execute("SELECT digest,frozen FROM local_refresh WHERE trade_date=? AND batch_id=?", scope).fetchone()
    if not record:
        return None, None
    digest, frozen = record
    _check(digest == _fingerprint([*scope, frozen]), "本地调度留档损坏")
    return json.loads(frozen), digest


def last_refresh(con, record, permit, now, *, basic=None, schedule=None, hints=None, progress=None):
    """Join the scheduler only to this exact live capture, within the same read."""
    if record[0] != "intraday":
        return None
    data, _ = _refresh_state(con, record[1:3])
    if (data and data["capture"] == record[4] and parse_timestamp(data["checked_at"]) <= now
            and now < parse_timestamp(permit["valid_until"])
            and permit["calendar"]["phase"] == market_phase(now)
            and record[1] == now.astimezone(CHINA).date().isoformat()):
        if schedule is not None:
            # Failures and cursors can advance without a new price capture.
            schedule.update(after=data["after"], failures=data["failures"])
        if progress is not None:
            progress.update({k: data[k] for k in ("market_sweep", "move_checks", "level_checks") if k in data})
        if basic is not None and data.get("basic_rows") and data.get("basic_scope") == _fingerprint(
                [permit["master"]["securities"], permit["calendar"]["phase"]]):
            basic.update(data["basic_rows"])
        if hints is not None and data.get("hints") and data.get("hint_scope") == _fingerprint(
                [permit["master"]["securities"], permit["calendar"]["phase"]]):
            hints.update({k: v for k, v in data["hints"].items()
                          if parse_timestamp(v["received_time"]) <= now < parse_timestamp(v["display_until"])})
        return data["summary"]
    return None


def signals_exist(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_signals'").fetchone()


def signal_key(day, entity, phase):
    # Compatible observations share the outward key. The batch and rule are
    # checked on every transition and may never substitute for original evidence.
    return _fingerprint(["intraday", entity, day, phase])


def signal_chain(con, day=None, *, verify=False):
    """Read the one local queue. A later event can only append to its original window."""
    if not signals_exist(con):
        return
    query = """SELECT a.*,e.kind,e.known_at,e.digest,e.version,j.target,t.at,d.event
                FROM session_signals a LEFT JOIN notice_events e ON a.event=e.id
                LEFT JOIN notice_jobs j ON j.event=a.event
                LEFT JOIN notice_steps t ON t.event=a.event AND t.stage='queued'
                LEFT JOIN notice_status d ON d.event=a.event"""
    if day:
        query += " WHERE a.trade_date=?"
    last = {}
    for row in con.execute(query + " ORDER BY a.event", (day,) if day else ()):
        event, key, version, trade, batch, entity, end, expired, raw, cap, proof = row[:11]
        kind, at, digest, seq, owner, queued, sent = row[11:]
        data = json.loads(raw)
        prior = last.get(key)
        first = data["first"]
        _check(key == signal_key(trade, entity, first["phase"]) and seq == version
               and (version == 1 and kind == "selection" and not prior
                    or prior and version == prior["version"] + 1 and prior["known_at"] <= at
                    and prior["first"] == first and prior["batch_id"] == batch and kind != "selection")
               and owner == "owner" and sent is None and at == queued == _utc(at) and _utc(end) == end
               and kind in ("selection", "risk", "review", "withdrawal", "correction", "recovery")
               and expired in (0, 1) and (expired or at < cap) and _utc(cap) == cap <= end
               and proof == _fingerprint([digest, cap])
               and digest == _fingerprint([prior and prior["digest"], *row[1:7], kind, at, raw]),
               "盘中信号版本、待审任务或原始判断不一致")
        if verify:
            _verify_origin(con, trade, batch, entity, version, data, at, end)
        last[key] = dict(data, event=event, signal_id=key, version=version, trade_date=trade, batch_id=batch,
                         entity_id=entity, expires_at=cap, expired=bool(expired), kind=kind, known_at=at, digest=digest)
        yield last[key]


def reviewable_origin(con, signal, checked):
    """Recheck a still-live trigger under current source rules, once per original capture."""
    origin = signal["origin"]
    digest = origin["capture"]
    if digest not in checked:
        record = con.execute("""SELECT * FROM captures WHERE mode='intraday' AND trade_date=?
                              AND batch_id=? AND as_of=?""",
                             (signal["trade_date"], origin["batch"], origin["as_of"])).fetchone()
        _check(record and record[4] == digest, "待审信号缺原始观测")
        snapshot, permit = _decode(record)
        try:
            analyze_session(snapshot, permit, parse_timestamp(signal["known_at"]))
            screen_risks(snapshot["screen"]["payload"], permit, _source)
        except ValueError:
            checked[digest] = False
        else:
            checked[digest] = True
    return checked[digest]


def signal_scan(con, prior, scans):
    """Return the exact scan behind a live trigger, once per origin in this write."""
    origin = prior["origin"]
    digest = origin["capture"]
    if digest not in scans:
        record = con.execute("""SELECT * FROM captures WHERE mode='intraday' AND trade_date=?
                               AND batch_id=? AND as_of=?""",
                             (prior["trade_date"], prior["batch_id"], origin["as_of"])).fetchone()
        _check(record and record[4] == digest, "盘中信号缺少同批筛选依据")
        snapshot, _ = _decode(record)
        payload = snapshot["screen"]["payload"]
        if payload["kind"] == "opening":
            matches = {_fingerprint(t): t for t in snapshot["observations"]
                       if t["payload"] and t["payload"]["kind"] == "matched"}
            quotes = {}
            for q in payload["opening"]["items"]:
                receipt = matches[q["observation_id"]]
                _check(receipt["entity_id"] == q["entity_id"], "开盘筛选与实际撮合不符")
                quotes[q["entity_id"]] = dict(q, source_time=receipt["source_time"],
                    price_cny=receipt["payload"]["price_cny_unadjusted"])
            scans[digest] = quotes
        else:
            scans[digest] = {q["entity_id"]: q for q in payload["quotes"]["items"]}
    quote = scans[digest][prior["entity_id"]]
    _check(quote["observation_id"] == prior["observation_id"]
           and parse_timestamp(quote["source_time"]) == parse_timestamp(prior["source_time"]),
           "盘中信号与原报价时刻不符")
    return scans[digest]


def _verify_origin(con, day, batch, entity, version, data, at, end):
    origin = data["origin"]
    if "capture" in origin:
        record = con.execute("""SELECT c.digest,s.kind,s.captured_at,s.frozen,s.digest FROM captures c
             LEFT JOIN session_screens s USING(mode,trade_date,batch_id,as_of)
             WHERE c.mode='intraday' AND c.trade_date=? AND c.batch_id=? AND c.as_of=?""",
                             (day, origin["batch"], origin["as_of"])).fetchone()
        _check(record and record[0] == origin["capture"] and origin["as_of"] <= at, "盘中变更缺同批原观测")
        if version == 1 or data["status"] == "有效":
            _check(record[1] and batch == origin["batch"], "触发信号缺同批筛选")
            key = ("intraday", day, batch, origin["as_of"], *record[1:3])
            screen = _read_screen(key, record[0], *record[3:])
            hit = next((e for e in screen["entries"] if e["entity_id"] == entity), None)
            _check(hit and hit["decision"]["status"] == "eligible" and _utc(screen["checked_at"]) == at
                   and hit["decision"]["expires_at"] == end and hit["price"] == data["price"]
                   and hit["observation_id"] == data["observation_id"]
                   and hit["decision"]["volume_shares"] == data["volume_shares"]
                   and hit["decision"]["amount_cny"] == data["amount_cny"]
                   and (version != 1 or (hit["decision"] == data["first"]["decision"]
                        and hit["reasons"] == data["first"]["reasons"] and screen["phase"] == data["first"]["phase"])),
                   "盘中信号与原命中、量价或时效不符")
    elif "exclusion" in origin:
        record = con.execute("""SELECT frozen FROM runs WHERE mode='daily' AND trade_date=?
                AND batch_id=? AND as_of<=?""", (day, batch, at)).fetchone()
        _check(record and data["status"] == "收盘撤回" and any(
            r["entity_id"] == entity and _fingerprint(r) == origin["exclusion"]
            for r in json.loads(record[0]).get("excluded", [])), "盘中收盘撤回缺当日停牌或无成交原件")
    elif "news" in origin:
        _check(con.execute("""SELECT 1 FROM news_events e JOIN signals s
                ON s.signal_id=e.signal_id AND s.mode=e.mode WHERE e.mode='daily' AND e.digest=?
                AND s.entity_id=? AND e.imported_at=?""", (origin["news"], entity, at)).fetchone(),
               "风险变更缺原事件")
    else:
        record = con.execute("""SELECT r.frozen FROM runs r JOIN signals s ON r.id=s.run_id
                WHERE r.mode='daily' AND r.trade_date=? AND r.batch_id=? AND s.entity_id=?
                AND s.signal_id=? AND r.as_of<=?""", (day, batch, entity, origin["close"], at)).fetchone()
        _check(record and any(r["snapshot_id"] == origin["snapshot"] and r["entity_id"] == entity
                              for r in json.loads(record[0])["rows"]), "盘中收盘复核缺同股同批原判")
