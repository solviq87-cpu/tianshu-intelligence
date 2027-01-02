"""One intraday scheduler for local arrivals and authorised live adapters."""

from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
import json
import os
import stat

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, _reject_constant, _source_id, _unique_object
from .collection_state import BASIC, HINT_WINDOW, RequestPending
from .journal import _transaction, _utc
from .facts import _canonical, _check, _fingerprint, _previous, _text
from .session import (_EVENTS, _millis, _natural, _reading, _refresh, _source, _priority, _market_slot, _focus_seconds,
                      _active_move, _analyze, _focus_due, _pending_move, _timeline, _trial, market_phase, validate_screen)
from .session_proof import market_minutes
from .session_receipt import _decode, _Resume, _refresh_state as _state, _risk_history, last_refresh
from .session_store import _apply_priorities, _exists, _other_quotes, _persist, _priorities

_FAILURES = {"timeout", "rate_limit", "zero_fields", "conflict"}
_ROUTES = ("primary", "fallback")
_MALFORMED = (ValueError, KeyError, TypeError, ArithmeticError, RecursionError, AttributeError)


def _latest(con):
    if _exists(con):
        return con.execute("""SELECT * FROM captures WHERE rowid=(
                              SELECT rowid FROM captures WHERE mode='intraday'
                              ORDER BY as_of DESC,rowid DESC LIMIT 1)""").fetchone()


def _routes(policy, permit):
    counts = {"timeout_ms", "base_seconds", "trip_after", "probe_size"}
    required = counts | {"primary", "trade_date", "batch_id", "evidence_ref"}
    _check(policy.keys() - {"subscription", "basic"} in (required, required | {"fallback"})
           and all(_natural(policy[k]) and policy[k] for k in counts)
           and _text(policy["evidence_ref"]) and permit["local_analysis_and_archive"] is True
           and all(policy[k] == permit[k] for k in ("trade_date", "batch_id")),
           "本机刷新需要同批授权、明确的超时、退避、熔断及探针预算")
    if "basic" in policy:
        item = policy["basic"]
        _check(item.keys() == {"format", "version", "valid_seconds"} and item["format"] in BASIC
               and BASIC[item["format"]] == _source_id(policy["primary"]["upstream"])
               and _text(item["version"]) and _natural(item["valid_seconds"])
               and 0 < item["valid_seconds"] <= 86400, "基础观察格式、版本或上游不符")
    if "subscription" in policy:
        events = policy["subscription"]
        _check(events.keys() == {"source", "upstream"}, "异动订阅须明确实际来源和上游")
        for origin in events.values():
            _source(origin, set(permit["sources"]), "intraday")
    routes, used = {}, set()
    for name in _ROUTES:
        if name not in policy:
            continue
        route = policy[name]
        _check(route.keys() == {"source", "upstream"}, "本机来源须明确标记上游")
        for label in route.values():
            _source(label, set(permit["sources"]), "intraday")
        identities = set(map(_source_id, route.values()))
        _check(not used.intersection(identities), "补缺来源或上游与主来源不独立")
        used.update(identities)
        routes[name] = route
    return routes


def check_refresh(con):
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='local_refresh'").fetchone():
        for scope in con.execute("SELECT trade_date,batch_id FROM local_refresh"):
            state, _ = _state(con, scope)
            _check(con.execute("""SELECT 1 FROM captures WHERE mode='intraday'
                                  AND trade_date=? AND batch_id=? AND digest=?""",
                               (*scope, state["capture"])).fetchone(), "本机刷新缺少关联的原始批次")


def _backoff(info, policy, now, threshold):
    n = info["consecutive"] - threshold
    if n < 0:
        return False
    elapsed = (now - parse_timestamp(info["at"])) // timedelta(seconds=1)
    return n >= elapsed.bit_length() or elapsed < policy["base_seconds"] * (2**n)


def _circuit(info, policy, now):
    if info["consecutive"] < policy["trip_after"]:
        return "正常"
    return "熔断" if _backoff(info, policy, now, policy["trip_after"]) else "试探"


def _gap(row, now, window, focus_seconds=None):
    # The primary attempt can outlive a quote. Check at dispatch, not at planning.
    # Losing the 15-second signal window alone does not invalidate basic data.
    if row["status"] == "观察":
        age = now - parse_timestamp(row["source_time"])
        return (now >= parse_timestamp(row["valid_until"]) or age >= window
                or (focus_seconds is not None and _priority(row, now) and age >= timedelta(seconds=focus_seconds)))
    return row["status"] in ("缺失", "过期", "阶段不符")


def _read_file(path, clock, timeout):
    # Do not follow links or let a pipe block the rest of an inbox.
    start = clock()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _check(stat.S_ISREG(os.fstat(fd).st_mode), "仅接收本机普通文件")
        chunks = []
        while True:
            chunk = stream.read(65536)
            if _millis(clock() - start) >= timeout:
                raise TimeoutError()
            if not chunk:
                break
            chunks.append(chunk)
    item = json.loads(b"".join(chunks).decode("utf-8"), parse_float=Decimal,
                      object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if _millis(clock() - start) >= timeout:
        raise TimeoutError()
    return item


def _unpack(item, routes, permit, now):
    common = {"trade_date", "batch_id", "source", "upstream", "received_time"}
    route = next((k for k, pair in routes.items() if all(item[f] == pair[f] for f in pair)), None)
    day, batch = permit["trade_date"], permit["batch_id"]
    stocks = permit["master"]["securities"]
    received = parse_timestamp(item["received_time"])
    _check(route and (item["trade_date"], item["batch_id"]) == (day, batch)
           and received <= now and received.astimezone(CHINA).date().isoformat() == day,
           "到件来源、时刻或批次不符")
    if "failure" in item:
        entities = item["entities"]
        _check(item.keys() == common | {"failure", "entities", "evidence_ref"}
               and _text(item["evidence_ref"]) and item["failure"] in _FAILURES
               and isinstance(entities, list) and entities and set(entities) <= stocks.keys(),
               "故障到件缺证")
        return route, [(e, received, item["failure"], None, _fingerprint([item, e])) for e in sorted(set(entities))]
    packets = item["observations"]
    _check(item.keys() == common | {"observations"} and isinstance(packets, list) and packets,
           "到件必须含原始 v0 观测")
    entries = []
    for packet in packets:
        validate_observation(packet)
        payload, entity = packet["payload"], packet["entity_id"]
        at = parse_timestamp(packet["received_time"])
        _check(packet["source"] == item["source"] and entity in stocks and at <= received
               and payload and payload["upstream"] == item["upstream"]
               and (payload["entity_id"], payload["trade_date"], payload["batch_id"]) == (entity, day, batch),
               "原件与到件来源、上游、证券、批次或接收时刻不符")
        reason = None
        try:
            _reading(packet, stocks[entity], day, batch, "intraday", set(permit["sources"]), received)
        except (KeyError, TypeError, ArithmeticError, ValueError):
            reason = "zero_fields" if payload.get("price_cny_unadjusted") == 0 else "conflict"
        entries.append((entity, at, reason, packet, _fingerprint(packet)))
    _check(max(e[1] for e in entries) == received, "文件接收时刻与原始回包不符")
    return route, entries


class _Round:
    def __init__(self, db, policy, clock, resume=None):
        self.db, self.policy, self.clock = db, policy, clock
        start = clock()
        with _transaction(db, start) as (con, _):
            locked = clock()
            _check(locked >= start, "本机时间发生回拨")
            start = locked
            record = _latest(con)
            _check(record, "请先导入获准当日盘中批次")
            self.resume = resume or _Resume()
            self.snapshot, self.permit = self.resume.read(record)
            self.scope = tuple(record[1:3])
            self.capture = record[4]
            self.data, self.digest = _state(con, self.scope)
            self._check_clock(con, start)
            self.history = _other_quotes(con, self.snapshot, self.permit, start)
            self.anchors = {}
            if "signal_policy" in self.permit:
                from .session_selection import _current, signal_anchors
                self.anchors = signal_anchors(_current(con, self.scope[0]), self.scope[1], market_phase(start))
            self.priorities = _priorities(con, start, self.permit)
            if self.priorities.watch_until or self.permit.get("signal_policy"):
                self.watch_revision = self._watch_revision(con, start)
        self.routes = _routes(policy, self.permit)
        self.phase = self.permit["calendar"]["phase"]
        self.view = self._project(self.snapshot, start)
        self.budget = self.snapshot.get("refresh")
        self.window = timedelta(minutes=market_minutes(self.budget))
        _check(self.budget and self.phase not in ("盘前", "午休", "收盘及盘后")
               and self.phase == market_phase(start), "未提供分组预算或不在已确认的交易阶段")
        self.data = self.data or dict(config=_fingerprint(policy), after=self.budget.get("after", {}),
            failures=self.budget.get("failures", {}).copy(), failed_by={}, retired={}, seen={}, circuits={
                route: dict(consecutive=0, reason=None) for route in self.routes})
        _check(self.data["config"] == _fingerprint(policy), "同批不得替换已确认的调度参数或来源")
        self.basic = policy.get("basic", {})
        self.full_table = self.basic.get("format") == "akshare-spot-em"
        self.bulk_attempted = False
        if self.basic:
            scope = _fingerprint([self.permit["master"]["securities"], self.phase])
            if self.data.get("basic_scope") != scope:
                self.data.update(basic_scope=scope, basic_rows={})
                self.data.pop("bulk_at", None)
        self.last = parse_timestamp(self.data.get("checked_at", self.snapshot["as_of"]))
        self.stats = dict(trade_date=self.scope[0], phase=self.phase, batches=[], accepted=0,
                          cancelled=0, rejected=0, discarded=0, waiting=[], backoff=[], formal=False)
        self.now()
        self.data["seen"] = {key: stamp for key, stamp in self.data["seen"].items()
                             if _millis(start - parse_timestamp(stamp)) < policy["timeout_ms"]}

    def _project(self, snapshot, now):
        # Re-evaluate freshness, policy, clock and risk even for unchanged ticks.
        view = _analyze(snapshot, self.permit, now, history=self.history, cache=self.resume)
        _apply_priorities(view["rows"], self.priorities, now)
        return view

    def _watch_revision(self, con, now):
        from .events import _has_events
        # Both sources are append-only. Do not decode a whole daily run or
        # the event history for each stock in a long, unchanged sweep.
        events = con.execute("""SELECT max(rowid) FROM news_events WHERE mode='daily' AND imported_at<=?""",
                             (_utc(now),)).fetchone()[0] if _has_events(con) else None
        daily = con.execute("""SELECT max(id) FROM runs WHERE mode='daily' AND trade_date=?""",
                            (_previous(self.scope[0]),)).fetchone()[0] if self.priorities.watch_until else None
        return events, daily

    def _check_watches(self, rows, now):
        from .batch import _read
        rows = list(rows)
        personal = [r for r in rows if r.get("personal_watch")]
        if personal:
            from .research_watch import licensed
            current = licensed(self.db, self.permit["master"]["securities"])
            self.priorities = self.priorities._replace(personal=frozenset(current))
            _apply_priorities(personal, self.priorities, now)
            now = self.now()
        pending = [r for r in rows if r.get("sector_watch") or r.get("trend_watch") or r.get("level_watch")]
        if not pending:
            return now
        with _read(self.db) as con:
            now = self.now()
            self._check_clock(con, now)
            latest = con.execute("""SELECT digest FROM captures WHERE mode='intraday'
                                    ORDER BY as_of DESC,rowid DESC LIMIT 1""").fetchone()
            _check(latest == (self.capture,), "盘中批次已变化，暂停按原依据补证")
            revision = self._watch_revision(con, now)
            if revision != self.watch_revision:
                self.priorities = _priorities(con, now, self.permit)
                self.watch_revision = revision
        now = self.now()
        _apply_priorities(pending, self.priorities, now)
        return now

    def now(self):
        now = self.clock()
        _check(now >= self.last and now.astimezone(CHINA).date().isoformat() == self.scope[0]
               and now < parse_timestamp(self.permit["valid_until"]) and market_phase(now) == self.phase,
               "本机时钟回拨、许可失效或交易阶段已改变")
        self.last = now
        return now

    @staticmethod
    def _check_clock(con, now):
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='capture_clock'").fetchone():
            last = con.execute("SELECT seen FROM capture_clock WHERE id=1").fetchone()
            _check(not last or last[0] <= _utc(now), "本机时间发生回拨")

    def _write(self, con, expected, now):
        self._check_clock(con, now)
        current = self.capture
        if current != expected:
            previous = con.execute("""SELECT digest FROM captures WHERE mode='intraday'
                                      ORDER BY as_of DESC,rowid DESC LIMIT 1 OFFSET 1""").fetchone()
            _check(previous == (current,), "读取期间已更换盘中批次，不写入迟到结果")
        latest = con.execute("""SELECT digest FROM captures WHERE mode='intraday'
                                ORDER BY as_of DESC,rowid DESC LIMIT 1""").fetchone()
        _check(latest == (expected,) and _state(con, self.scope)[1] == self.digest,
               "本机调度期间当前批次或记录已切换")
        from .session_selection import apply_signals
        apply_signals(con, self.view, now, anchors=self.anchors)
        self.stats.update(formal=self.view["formal"], checked_at=now.isoformat(), coverage=self.view["coverage"], circuits={
            k: dict(state=_circuit(v, self.policy, now), consecutive=v["consecutive"],
                    reason=v["reason"], source=self.routes[k]["source"]) for k, v in self.data["circuits"].items()})
        self.data.update(capture=expected, checked_at=now.isoformat(), summary=self.stats)
        frozen = _canonical(self.data)
        self.digest = _fingerprint([*self.scope, frozen])
        con.execute("""CREATE TABLE IF NOT EXISTS local_refresh(trade_date TEXT, batch_id TEXT,
                       digest TEXT NOT NULL, frozen TEXT NOT NULL, PRIMARY KEY(trade_date,batch_id))""")
        con.execute("INSERT OR REPLACE INTO local_refresh VALUES(?,?,?,?)", (*self.scope, self.digest, frozen))

    @contextmanager
    def _locked(self, now):
        # UI reads also move the persistent clock forward. Sample again
        # after the writer lock and re-evaluate the entire live decision at
        # that point. No caller-supplied timestamp or future DB watermark is
        # allowed to move this clock forward.
        with _transaction(self.db, now) as (con, _):
            now = self.now()
            self._check_clock(con, now)
            yield con, now

    def _commit(self, packets, now, *, screen=None):
        with self._locked(now) as (con, now):
            self._commit_locked(con, packets, now, screen=screen)

    def _commit_locked(self, con, packets, now, *, screen=None):
        if not packets and screen is None:
            self.view = self._project(self.snapshot, now)
            self._write(con, self.capture, now)
            return
        _check(now > parse_timestamp(self.snapshot["as_of"]), "本机批次时刻未前进，不改写原件")
        snapshot = self.snapshot | dict(as_of=now.isoformat(), observations=self.snapshot["observations"] + packets,
            refresh=self.budget | dict(after=self.data["after"], failures=self.data["failures"].copy()))
        # A price refresh is never another ranking publication.
        snapshot.pop("screen", None)
        if screen is not None:
            _check(now < parse_timestamp(screen["payload"]["valid_until"])
                   and _millis(now-parse_timestamp(screen["received_time"])) < self.policy["timeout_ms"],
                   "筛选窗口已过期")
            snapshot["screen"] = screen
        self.view = self._project(snapshot, now)
        digest = _persist(self.db, snapshot, self.permit, self.view, now, None, connection=con,
                          append_to=(self.snapshot, self.capture, self.resume.receipts),
                          on_append=lambda con, key: self._write(con, key, now))
        _check(digest, "本批已经处理")
        if screen is not None:
            # A new scan can veto subsequent batches of this very round.
            risks, _ = _risk_history(con, self.permit, _utc(now))
            self.priorities = self.priorities._replace(risks=risks)
        self.snapshot, self.capture = snapshot, digest
        self.resume.appended(snapshot, digest)
        if self.resume.originals is not None:
            self.resume.originals.update(_original(p) for p in packets if p["payload"] and p["quality"] == "available")

    def _fresh(self, entry, now):
        entity, at, reason, packet, key = entry
        retired = self.data["retired"].get(entity)
        if key in self.data["seen"] or (retired and at <= parse_timestamp(retired)):
            self.stats["discarded"] += 1
            return False
        if _millis(now - at) >= self.policy["timeout_ms"]:
            self.stats["cancelled"] += 1
            return False
        if packet and not reason and (packet["quality"] != "available"
                or parse_timestamp(packet["payload"]["valid_until"]) <= now
                or market_phase(parse_timestamp(packet["source_time"])) != self.phase):
            self.stats["discarded"] += 1
            return False
        return True

    def _inbox(self, inbox):
        _check(not inbox.is_symlink() and inbox.is_dir(), "到件目录须为本机目录")
        events, arrivals, unique = [], defaultdict(list), set()
        frozen = set(map(_fingerprint, self.snapshot["observations"]))
        for path in sorted(inbox.glob("*.json")):
            try:
                doc = _read_file(path, self.clock, self.policy["timeout_ms"])
                route, entries = _unpack(doc, self.routes, self.permit, self.clock())
            except TimeoutError:
                self.stats["cancelled"] += 1
                continue
            except (ValueError, OSError, KeyError, TypeError, ArithmeticError, RecursionError, AttributeError):
                self.stats["rejected"] += 1
                continue
            now = self.now()
            for entry in entries:
                entity, at, reason, packet, key = entry
                if key in unique or key in frozen:
                    self.stats["discarded"] += 1
                    continue
                unique.add(key)
                if not self._fresh(entry, now):
                    continue
                if not reason and packet["payload"]["kind"] in _EVENTS:
                    if route == "primary":
                        events.append(entry)
                    continue
                arrivals[route, entity].append(entry)
        return events, arrivals

    def _events(self, events):
        if not events:
            return
        now = self.now()
        events = [e for e in events if self._fresh(e, now)]
        packets = [e[3] for e in events]
        if not packets:
            return
        # Quarantine contradictory focus changes instead of blocking other lanes.
        committed = self.resume.grouped
        invalid, _ = _trial(self.snapshot, self.permit, packets, now, self.history, self.resume)
        if invalid:
            events = [e for e in events if e[0] not in invalid]
            self.stats["rejected"] += len(packets) - len(events)
        with self._locked(now) as (con, now):
            events = [e for e in events if self._fresh(e, now)]
            if len(events) != len(packets):
                self.resume.grouped = committed
            if not events:
                return
            packets = [e[3] for e in events]
            if self.stats.get("active"):
                # Only a newly ingested live move opens an extra gap. Neither
                # replay nor a pre-existing display event may increase usage.
                for packet in packets:
                    if packet["payload"]["kind"] == "move":
                        self.data.setdefault("move_checks", {})[packet["entity_id"]] = None
            self.data["seen"].update((key, at.isoformat()) for _, at, _, _, key in events)
            self.stats["accepted"] += len(packets)
            self._commit_locked(con, packets, now)
        if self.resume.originals is not None:
            self.originals.update(_original(p) for p in packets)

    def _screen(self, packet):
        """Bind the original market scan to already received quotes, never future ones."""
        now = self.now()
        previous = self.view
        try:
            screen = deepcopy(packet)
            p = screen["payload"]
            p.setdefault("known_at", screen["received_time"])
            validate_screen(self.snapshot | {"screen": screen}, set(self.permit["sources"]), now)
            captured = parse_timestamp(p["captured_at"])
            _check(self.phase == market_phase(captured) and now < parse_timestamp(p["valid_until"])
                   and _millis(now - parse_timestamp(screen["received_time"])) < self.policy["timeout_ms"],
                   "筛选窗口已过期")
            rows = {r["entity_id"]: r for r in self.view["rows"]}
            opening = p["kind"] == "opening"
            group = p["opening" if opening else "quotes"]
            for item in (group or {}).get("items", []):
                row = rows[item["entity_id"]]
                quote = row["auction"]["matched"] if opening else row
                if not opening and quote.get("received_time") and parse_timestamp(quote["received_time"]) > captured:
                    # An intervening print cannot erase a prior hard veto.
                    # Resolve only what was actually on the local tape then.
                    # Ranking still binds to the *current* price in _rank.
                    tape = self.resume.grouped.groups[item["entity_id"]]
                    prices = _timeline((r for r in tape if r[1] <= captured), captured)[1]
                    _check(prices, "筛选时尚未收到该报价")
                    (stamp, _, kind, quality, end, quote), conflict = prices[-1]
                    _check(not conflict and kind == "trade" and quality == "available" and captured < end
                           and stamp == parse_timestamp(item["source_time"])
                           and Decimal(quote["price"]) == item["price_cny"], "筛选时原成交未核齐")
                _check(parse_timestamp(quote["received_time"]) <= captured, "筛选时尚未收到该报价")
                _check(item.setdefault("observation_id", quote["observation_id"]) == quote["observation_id"],
                       "筛选与本机原件不符")
                if not opening:
                    _check(parse_timestamp(item.setdefault("received_time", quote["received_time"]))
                           == parse_timestamp(quote["received_time"]), "成交实收时刻冲突")
            self._commit([], now, screen=screen)
        except _MALFORMED:
            self.view = previous
            self.stats["rejected"] += 1
        else:
            self.stats["screens"] += 1

    def _incoming(self, packets, route, now, *, requested=(), since=None):
        """Reject unrelated replies per security. A new receipt cannot re-date an event."""
        arrivals, events, screens = defaultdict(list), [], []
        if not isinstance(packets, (list, tuple)):
            self.stats["rejected"] += 1
            return arrivals, []
        pair = self.routes[route]
        if since is None and route == "primary":
            pair = self.policy.get("subscription", pair)
        requested = set(requested)
        staged_events = set()
        for packet in packets:
            try:
                # Never let a later callback mutate an already validated packet.
                packet = deepcopy(packet)
                validate_observation(packet)
                receipt = parse_timestamp(packet["received_time"])
                payload = packet["payload"]
                _check(packet["source"] == pair["source"] and payload and payload["upstream"] == pair["upstream"]
                       and (since is None or since <= receipt) and receipt <= now, "批次实收或来源不符")
                if packet["entity_id"] == "CN:market:A":
                    _check(route == "primary" and _millis(now - receipt) < self.policy["timeout_ms"],
                           "原筛选来源或时效不符")
                    _check(isinstance(payload.get("kind"), str), "缺少原筛选类型")
                    screens.append(packet)
                    continue
                item = dict(pair, trade_date=self.scope[0], batch_id=self.scope[1],
                            received_time=packet["received_time"], observations=[packet])
                _, (entry,) = _unpack(item, {route: pair}, self.permit, now)
                entity, _, reason, _, _ = entry
                if not reason and payload["kind"] in _EVENTS:
                    _check(route == "primary", "异动须来自主来源")
                    identity = _original(packet)
                    if identity in self.originals or identity in staged_events:
                        self.stats["discarded"] += 1
                    elif self._fresh(entry, now):
                        events.append(entry)
                        staged_events.add(identity)
                else:
                    _check(entity in requested, "回包包含未请求的证券")
                    arrivals[route, entity].append(entry)
            except _MALFORMED:
                self.stats["rejected"] += 1
        self._events(events)
        # Different strategies can arrive with the very same print. Preserve
        # receipt order, rejecting conflicting copies of a single publication.
        groups = defaultdict(list)
        for item in screens:
            groups[item["payload"]["kind"], _utc(item["source_time"])].append(item)
        accepted = []
        for copies in groups.values():
            if any(item != copies[0] for item in copies[1:]):
                self.stats["rejected"] += len(copies)
            else:
                accepted.append(copies[0])
                self.stats["discarded"] += len(copies) - 1
        return arrivals, accepted

    def _pull(self, fetch, route, entities, start):
        reason, packets = None, []
        try:
            packets = fetch(route, entities.copy())
        except RequestPending:
            # The reader has not issued a request. No failure, fallback or probe.
            raise
        except ConnectionRefusedError:
            reason = "rate_limit"
        except OSError:
            reason = "timeout"
        except _MALFORMED:
            reason = "conflict"
        now = self.now()
        if _millis(now - start) >= self.policy["timeout_ms"]:
            reason = "timeout"
        if reason == "timeout":
            self.stats["cancelled"] += len(entities)
        if reason:
            return defaultdict(list), [], reason, None
        if self.basic and route == "primary":
            from .quote_rows import BasicRows
            _check(isinstance(packets, BasicRows) and start <= packets.received <= now,
                   "基础观察来源或本地实收时点不符")
            return defaultdict(list), [], None, packets
        arrivals, screens = self._incoming(packets, route, now, requested=entities, since=start)
        current = []
        for screen in screens:
            # A completed scan may ride with newer ticks. Bind it to the receipts
            # already on file before those ticks advance the current projection.
            captured = parse_timestamp(screen["source_time"])
            if arrivals and all(entry[1] > captured for group in arrivals.values() for entry in group):
                self._screen(screen)
            else:
                current.append(screen)
        return arrivals, current, None, None

    def _focus_ready(self, row, now):
        if not _priority(row, now):
            return False
        if "priority_seconds" not in self.budget:
            return True
        # Recheck a queued fast slot if its move or level has since expired.
        # A new, delayed primary response can still require the independent
        # gap fill belonging to this same request.
        if row["received_time"] and parse_timestamp(row["received_time"]) > self.planned_at:
            return True
        failure = self.planned_failures.get(row["entity_id"])
        return now >= _focus_due(row, now, _focus_seconds(row, self.budget, now), failure,
                                 self.planned_moves.get(row["entity_id"]))

    def _batch(self, lane, route, entities, arrivals, fetch=None, *, limited=False):
        now = self.now()
        circuit = self.data["circuits"][route]
        phase = _circuit(circuit, self.policy, now)
        if phase == "熔断":
            return

        def interval(row):
            return _focus_seconds(row, self.budget, now) if fetch is not None else None

        scheduled = self.sweep is not None and (lane == "market" or self.full_table and route == "primary")
        if scheduled:
            # One whole-table export consumes a full sweep even when a
            # single missing focus quote prompted it. A failed export must
            # not cause another export for each group of unresolved names.
            slot = _market_slot(self.budget, now)
            if not slot or self.sweep.get("at") != _utc(slot) or not self.budget["limits"]["market"]:
                return
            assigned = self.sweep.get(route, {})
            if "*" in assigned:
                return
            entities = [e for e in entities if e not in assigned]
            if not entities:
                return
            fetch = partial(fetch, sweep_at=slot)
        if self.full_table and route == "primary":
            if self.bulk_attempted or (not scheduled and "bulk_at" in self.data and
                                       now - parse_timestamp(self.data["bulk_at"]) < self.window):
                return
            # A table with no usable rows is one failed item, even when the
            # next scheduler tick points at a different group of securities.
            if "bulk_at" not in self.data and _backoff(circuit, self.policy, now, 1):
                self.stats["bulk_backoff"] = True
                return
        by_id = {r["entity_id"]: r for r in self.view["rows"]}
        hint_only = (self.basic and route == "primary" and lane != "market"
                     and self.stats.get("timed_priority"))
        if hint_only:
            # A timed outage may leave an entire focus-only watchlist blank.
            # Only missing displays qualify. Never replace or obscure a price.
            hints = self.data["basic_rows"]
            entities = [e for e in entities if by_id[e]["status"] == "缺失" and not by_id[e].get("previous_quote")
                        and (e not in hints or now >= parse_timestamp(hints[e]["display_until"]))]
        if route == "fallback":
            primary_down = limited or _circuit(self.data["circuits"]["primary"], self.policy, now) == "熔断"

            def missing(entity):
                row = by_id[entity]
                if (lane == "event" and row["status"] == "观察" and entity in self.planned_moves
                        and self.planned_moves[entity] is None
                        and _pending_move(row)):
                    return True
                failed = primary_down or self.data["failed_by"].get(entity) == "primary"
                if scheduled:
                    primary = self.sweep.get("primary", {})
                    if primary.get(entity):
                        return False
                    # Includes a crash after reservation and before receipt.
                    failed = failed or entity in primary or "*" in primary
                if scheduled and failed and row["status"] in ("观察", "缺失", "过期", "阶段不符"):
                    # A still-visible print from the previous sweep cannot
                    # conceal today's new batch missing this name.
                    if not row["received_time"] or parse_timestamp(row["received_time"]) < slot:
                        return True
                # A time-free table can cover a base display only. Focus and
                # event lanes still require a separately authorized timed feed.
                if self.basic and lane == "market" and not failed:
                    hint = self.data["basic_rows"].get(entity)
                    if hint and now < parse_timestamp(hint["display_until"]):
                        return False
                if self.basic and lane in ("event", "focus"):
                    # First timed request for this slot. A conflict stays
                    # isolated until an independently timed newer print.
                    return True
                repeat = (failed or self.basic) and (lane == "focus" or row["focus"] or row.get("priority"))
                if _gap(row, now, self.window, interval(row) if repeat else None):
                    return True
                # Late focus trades remain observation-only. Other lanes
                # cannot spend the extra quota for immediate decisions.
                return (fetch is not None and _priority(row, now) and row["status"] == "观察"
                        and row.get("kind") == "trade"
                        and now - parse_timestamp(row["source_time"]) > timedelta(seconds=15))

            entities = [e for e in entities if missing(e)]
        if phase == "试探" and fetch is not None:
            entities = entities[:self.policy["probe_size"]]
        if not entities:
            return
        if lane == "focus":
            # Use the same request clock for permission, eligibility and timeout.
            now = self._check_watches((by_id[e] for e in entities), self.now())
            entities = [e for e in entities if self._focus_ready(by_id[e], now)]
            if not entities:
                return
        archive = self.auction is not None and route == "primary"
        if archive:
            entity, = entities
            previous = self.auction(entity)
            if previous:
                at, final = previous
                # The reader owns the actual receipt even after a rollback.
                # The timed fallback, if licensed, retains its own gap.
                seconds = interval(by_id[entity]) or self.window.total_seconds()
                if market_phase(at) == self.phase and (final or now - at < timedelta(seconds=seconds)):
                    return
        basic = None
        if fetch is not None:
            start = now if lane == "focus" else self.now()
            if lane == "event":
                entities = [e for e in entities if _active_move(by_id[e], start)]
                if not entities:
                    return
            arrivals, screens, failure, basic = self._pull(fetch, route, entities, start)
            if self.full_table and route == "primary":
                # One upstream export per round, even on timeout or malformed data.
                self.bulk_attempted = True
            now = self.now()
            if archive and not failure:
                entry = self.auction(entity)
                _check(entry and start <= entry[0] <= now and not arrivals and not screens,
                       "竞价归档与本次请求不符")
                # Assembly is neither a timed quote nor a provider conflict.
                # It cannot clear a failure or trip the opening price circuit.
                self.data["after"][lane] = entity
                self.stats["batches"].append(dict(lane=lane, route=route, source=self.routes[route]["source"],
                    entities=entities, status="archive", accepted=0, probe=phase == "试探",
                    received_time=_utc(entry[0]), oldest_age_ms=None))
                return
        touched, errors, packets, receipts = [], {}, [], []
        proposed, corrections, staged = set(), set(), {}
        for entity in entities:
            row = by_id[entity]
            newest = self.history.get(entity, {}).get("latest")
            if row["source_time"]:
                stamp = parse_timestamp(row["source_time"])
                newest = max(stamp, newest) if newest else stamp
            candidates = []
            before_corrections = len(corrections)
            for entry in arrivals[route, entity]:
                _, at, reason, packet, key = entry
                if not self._fresh(entry, now):
                    continue
                if ((circuit.get("resumed_at") and at <= parse_timestamp(circuit["resumed_at"]))
                        or (phase == "试探" and (at <= parse_timestamp(circuit["at"])
                                                   or _circuit(circuit, self.policy, at) == "熔断"))):
                    self.stats["discarded"] += 1
                    continue
                if not reason and newest and parse_timestamp(packet["source_time"]) < newest:
                    # Keep intervening prints since a trigger/reset, same-time
                    # corrections and late totals from the ranking universe.
                    # A peer may contradict the scan without replacing its price.
                    original = _original(packet)
                    stamp = original[1]
                    if (original not in self.originals and original not in proposed
                            and (entity in self.anchors and stamp >= self.anchors[entity]
                                 or self.anchors and packet["payload"].get("trade_detail")
                                 or any(r[0] == stamp and r[2] == original[2]
                                        for r in self.resume.grouped.groups[entity]))):
                        proposed.add(original)
                        corrections.add(id(packet))
                        packets.append(packet)
                        receipts.append(at)
                        staged[id(packet)] = key, at.isoformat()
                    else:
                        self.stats["discarded"] += 1
                    continue
                candidates.append(entry)
            if not candidates:
                if fetch is not None or len(corrections) > before_corrections:
                    touched.append(entity)
                    if basic is None or entity not in basic.rows:
                        errors[entity] = failure or "conflict"
                continue
            touched.append(entity)
            before = len(packets)
            for _, at, reason, packet, key in candidates:
                receipts.append(at)
                if reason:
                    self.data["seen"][key] = at.isoformat()
                    errors[entity] = reason
                else:
                    if fetch is not None:
                        original = _original(packet)
                        if original in self.originals or original in proposed:
                            self.stats["discarded"] += 1
                            continue
                        proposed.add(original)
                    packets.append(packet)
                    staged[id(packet)] = key, at.isoformat()
            # A replay with a new receipt cannot fill a gap or prove recovery.
            if fetch is not None and len(packets) == before and (
                    scheduled or phase == "试探" or lane == "event" and _pending_move(row)
                    or _gap(row, now, self.window, interval(row))):
                errors.setdefault(entity, "conflict")
            if phase == "试探" and len(touched) >= self.policy["probe_size"]:
                break
        if not touched:
            return
        if (fetch is not None and not hint_only
                and (route == "primary" or limited or self.stats.get("timed_priority") and lane != "market")):
            # A subsequent wait must resume after the last attempted group,
            # never after the planned end of the queue.
            self.data["after"] = self.data["after"] | {lane: touched[-1]}
        committed = self.resume.grouped
        initial_count = len(packets)
        if packets:
            invalid, conflict = _trial(self.snapshot, self.permit, packets, now, self.history, self.resume)
            errors.update(dict.fromkeys(invalid | conflict, "conflict"))
            if invalid:
                self.stats["rejected"] += sum(p["entity_id"] in invalid for p in packets)
                packets = [p for p in packets if p["entity_id"] not in invalid]
        with self._locked(now) as (con, now):
            if self.basic and route == "primary" and basic is None:
                # A failed replacement is not a current receipt.
                if self.full_table:
                    self.data["basic_rows"].clear()
                    self.data.pop("bulk_at", None)
                else:
                    for entity in touched:
                        self.data["basic_rows"].pop(entity, None)
            if basic is not None:
                # Keep a display receipt only. It must never enter a capture,
                # contribute a source timestamp or displace a priced trade.
                local = self.data["basic_rows"]
                if self.full_table:
                    local.clear()
                else:
                    for entity in touched:
                        local.pop(entity, None)
                kept = {k: v for k, v in basic.rows.items() if now < parse_timestamp(v["display_until"])}
                if self.full_table:
                    if kept:
                        self.data["bulk_at"] = _utc(basic.received)
                    else:
                        self.data.pop("bulk_at", None)
                self.stats["rejected"] += basic.rejected
                self.stats["basic_received"] = self.stats.get("basic_received", 0) + len(kept)
                self.stats["cancelled"] += len(basic.rows) - len(kept)
                errors.update(dict.fromkeys((basic.rows.keys() - kept.keys()) & set(touched), "timeout"))
                local.update(kept)
                receipts.append(basic.received)
            # Recheck after waiting for the writer lock. Do not let an
            # expired tick reveal an older price or one side of a conflict.
            expired = {}
            for p in packets:
                if (_millis(now - parse_timestamp(p["received_time"])) >= self.policy["timeout_ms"]
                        or parse_timestamp(p["payload"]["valid_until"]) <= now):
                    entity, at = p["entity_id"], parse_timestamp(p["source_time"])
                    expired[entity] = max(at, expired.get(entity, at))
            if expired:
                kept = [p for p in packets if p["entity_id"] not in expired
                        or parse_timestamp(p["source_time"]) > expired[p["entity_id"]]]
                self.stats["cancelled"] += len(packets) - len(kept)
                errors.update(dict.fromkeys(expired.keys() - {p["entity_id"] for p in kept}, "timeout"))
                packets = kept
            if len(packets) != initial_count:
                self.resume.grouped = committed
            self.data["seen"].update(staged[id(p)] for p in packets)
            amended = sum(id(p) in corrections for p in packets)
            if amended:
                self.stats["corrections"] = self.stats.get("corrections", 0) + amended
            reason = next(iter(errors.values()), None)
            if phase == "试探" and not reason:
                circuit["resumed_at"] = now.isoformat()
            circuit.update(reason=reason, consecutive=circuit["consecutive"] + 1 if reason else 0,
                           at=now.isoformat() if reason else None)
            failures = self.data["failures"]
            for entity in touched:
                if hint_only:
                    # Display coverage cannot resolve or deepen a timed failure.
                    continue
                if entity in errors:
                    self.data["failed_by"][entity] = route
                    failures[entity] = dict(reason=errors[entity], at=now.isoformat(),
                        consecutive=failures.get(entity, {}).get("consecutive", 0)+1,
                        base_seconds=self.policy["base_seconds"])
                else:
                    failures.pop(entity, None)
                    self.data["failed_by"].pop(entity, None)
            self.stats["accepted"] += len(packets)
            if lane == "focus" and fetch is not None and not hint_only:
                # Count this attempt against the original source print, not
                # the response. A restart cannot spend the same watch again.
                for entity in touched:
                    if by_id[entity].get("level_watch"):
                        self.data.setdefault("level_checks", {})[entity] = by_id[entity]["source_time"]
            if lane == "event" and fetch is not None and not hint_only:
                # Spend the attempt even for an imported move or a replay.
                # Only the original live subscription may open an additional
                # gap in this round. A reader wait never reaches this point.
                checks = self.data.setdefault("move_checks", {})
                checks.update(dict.fromkeys(touched, _utc(now)))
            if scheduled and (basic is not None or packets):
                # This journal protects spending, never availability. Only
                # a validated, current batch can suppress the other route.
                delivered = (kept.keys() if basic is not None else
                             {p["entity_id"] for p in packets if id(p) not in corrections
                              and parse_timestamp(p["received_time"]) - parse_timestamp(p["source_time"]) < self.window})
                self.sweep[route].update(dict.fromkeys(delivered - errors.keys(), True))
            self.stats["batches"].append(dict(lane=lane, route=route, source=self.routes[route]["source"],
                entities=touched, status=reason or "ok", accepted=len(packets), probe=phase == "试探",
                **({"basic_received": len(kept)} if basic is not None else {}),
                received_time=max(receipts).isoformat() if receipts else None,
                oldest_age_ms=_millis(now-min(receipts)) if receipts else None))
            self._commit_locked(con, packets, now)
        self.originals.update(_original(p) for p in packets)
        if fetch is not None:
            for screen in screens:
                self._screen(screen)

    def _supplement(self, fetch, deadline):
        from .quote_rows import read_hint
        stocks = self.permit["master"]["securities"]
        scope = _fingerprint([stocks, self.phase])
        if self.data.get("hint_scope") != scope:
            self.data.update(hint_scope=scope, hints={})
        now = self._check_watches((r for r in self.view["rows"] if r["status"] == "缺失"), self.now())
        hints = self.data["hints"]
        for key in list(hints):
            if now >= parse_timestamp(hints[key]["display_until"]):
                del hints[key]
        try:
            reply = fetch(self.view["rows"], self.data.get("basic_rows", {}),
                          active_hints=hints, deadline=deadline)
            if reply:
                endpoint, body, raw, received, entity = reply
                _check(now <= received <= self.now(), "低频观察实收时点不符")
                if endpoint == "tickflow-quotes":
                    from .tickflow import read_quote
                    item = read_quote(body, raw, received, self.scope[0],
                                      entity=entity, stock=stocks.get(entity))
                else:
                    item = read_hint(endpoint, body, raw, received, self.scope[0],
                                     entity=entity, stock=stocks.get(entity))
                hints[entity or "changedist"] = item
                self.stats["hint_received"] = 1
        except RequestPending as wait:
            if wait.limited:
                self.stats["hint_unavailable"] = True
        except (OSError, *_MALFORMED):
            self.stats["hint_unavailable"] = True

    def run(self, inbox=None, *, fetch=None, events=(), inactive=(), hint=None, sweep=None, auction=None):
        self.auction = auction
        if self.resume.originals is None:
            self.resume.originals = {_original(p) for p in self.snapshot["observations"]
                                     if p["payload"] and p["quality"] == "available"}
        self.originals = self.resume.originals.copy()
        if fetch is None:
            events, arrivals = self._inbox(inbox)
            self._events(events)
        else:
            self.stats.update(active=True, screens=0)
            arrivals, screens = self._incoming(events, "primary", self.now())
            for screen in screens:
                self._screen(screen)
        now = self.now()
        self.view = self._project(self.snapshot, now)
        # An unfilled primary failure must not hold back an independent arrival.
        failures = self.data["failures"].copy()
        for row in self.view["rows"]:
            e = row["entity_id"]
            if (self.data["failed_by"].get(e) == "primary"
                    and _gap(row, now, self.window)
                    and arrivals.get(("fallback", e)) and not arrivals.get(("primary", e))):
                failures.pop(e, None)
        retired = self.data["retired"]
        pending = {e: until for e, until in self.budget.get("in_flight", {}).items()
                   if e not in retired or parse_timestamp(until) > parse_timestamp(retired[e])}
        schedule = self.budget | dict(after=self.data["after"], failures=failures, in_flight=pending)
        self.sweep = sweep
        if sweep is not None:
            slot = _market_slot(self.budget, now)
            if slot and sweep.get("at") != _utc(slot):
                sweep.clear()
                sweep.update(at=_utc(slot), backup="fallback" in self.routes)
            if self.full_table and "fallback" not in self.routes:
                sweep["bulk_only"] = True
            # Read-only projection in the workspace. The quota journal is
            # the authority and reserves each batch before network I/O.
            self.data["market_sweep"] = sweep
        timed = bool(self.basic and "fallback" in self.routes and "fallback" not in inactive)
        self.planned_at, self.planned_failures = now, failures
        self.planned_moves = self.data.get("move_checks", {}).copy()
        plan = _refresh(self.view["rows"], schedule, now, basic=self.data.get("basic_rows"),
                        timed=timed, progress=self.data)
        if timed:
            self.stats["timed_priority"] = True
        if fetch is None:
            self.data["after"] = plan["after"]
        retired.update(dict.fromkeys(plan["cancelled"], now.isoformat()))
        self.stats.update(waiting=plan["waiting"], backoff=plan["backoff"], cancelled=len(plan["cancelled"])
                          + self.stats["cancelled"])
        selected = {entity for batch in plan["batches"] for entity in batch["entities"]}
        deferred = None
        # Bound a long sweep at batch boundaries. Resume the market cursor
        # on the next tick, after rechecking new events and the focus lane.
        deadline = None
        if fetch is not None and schedule["limits"]["focus"]:
            for row in self.view["rows"]:
                if row["status"] == "暂停":
                    continue
                checked = self.data.get("level_checks", {}).get(row["entity_id"])
                seconds = _focus_seconds(row, schedule, now, checked)
                if seconds is None:
                    continue
                interval = timedelta(seconds=seconds)
                due = now + interval
                if row["entity_id"] not in selected:
                    if "priority_seconds" in schedule:
                        upcoming = _focus_due(row, now, seconds, failures.get(row["entity_id"]),
                                              self.planned_moves.get(row["entity_id"]))
                        if upcoming > now:
                            due = upcoming
                    elif row.get("price"):
                        upcoming = max(parse_timestamp(row["source_time"]) + interval,
                                       parse_timestamp(row["received_time"]) + timedelta(seconds=5))
                        if upcoming > now:
                            due = min(due, upcoming)
                deadline = min(deadline, due) if deadline else due
        swept = False
        try:
            for batch in plan["batches"]:
                if batch["lane"] == "market":
                    if deadline and (swept or "priority_seconds" in schedule) and self.now() >= deadline:
                        break
                    swept = True
                entities = [e for e in batch["entities"] if e not in plan["cancelled"]]
                limited = auction is not None or "primary" in inactive
                # If the main format has no source clock, a priority quote
                # is always a gap. Do not wait for a whole table to fill it.
                routes = ("fallback", "primary") if timed and batch["lane"] != "market" else self.routes
                for route in routes:
                    if route in inactive:
                        continue
                    try:
                        self._batch(batch["lane"], route, entities, arrivals, fetch, limited=limited)
                    except RequestPending as wait:
                        # A wait for archive-only evidence cannot block an
                        # independent timed quote. An ordinary price wait
                        # still never authorizes a second request.
                        archive_wait = route == "primary" and auction is not None
                        if (not wait.limited and not archive_wait) or not (self.routes.keys() - {route} - set(inactive)):
                            raise
                        self.stats[route + "_retry_at"] = _utc(wait.due)
                        limited = route == "primary"
                # A sweep can discover its first qualifying print after the plan
                # was built. Hand back at its deadline, never fetch it inline.
                if fetch is not None and "priority_seconds" in schedule and self.permit.get("signal_policy"):
                    fresh = set(entities)
                    for row in self.view["rows"]:
                        if (row["entity_id"] in fresh and row.get("level_watch")
                                and parse_timestamp(row["received_time"]) >= self.planned_at):
                            due = parse_timestamp(row["received_time"]) + timedelta(seconds=schedule["priority_seconds"])
                            deadline = min(deadline, due) if deadline else due
            else:
                self.data["after"] = plan["after"]
        except RequestPending as wait:
            deferred = wait
        covered = {entity for batch in self.stats["batches"] if batch["status"] != "archive" for entity in batch["entities"]}
        unfilled = selected - covered
        if unfilled:
            focus = {e for b in plan["batches"] if b["lane"] == "focus" for e in b["entities"]}
            events = {e for b in plan["batches"] if b["lane"] == "event" for e in b["entities"]}
            unfilled -= {r["entity_id"] for r in self.view["rows"]
                         if (r["entity_id"] in focus and not self._focus_ready(r, self.last))
                         or (r["entity_id"] in events and not _active_move(r, self.last))}
        outstanding = set(plan["waiting"]) | unfilled
        if timed and outstanding:
            # A gap in the base table may have used the independent timed route.
            # Its attempt already counts, even if the response requires backoff.
            outstanding.difference_update(e for batch in self.stats["batches"]
                                          if batch["lane"] == "market" and batch["route"] == "fallback"
                                          for e in batch["entities"])
        if self.full_table and self.data["basic_rows"]:
            priority = {r["entity_id"] for r in self.view["rows"] if timed and _priority(r, self.last)}
            outstanding -= {e for e, v in self.data["basic_rows"].items()
                            if e not in priority and parse_timestamp(v["display_until"]) > self.last}
        self.stats["waiting"] = sorted(outstanding)
        if hint and deferred is None and (not deadline or self.now() + HINT_WINDOW < deadline):
            self._supplement(hint, deadline)
        self._commit([], self.now())
        if deferred is not None:
            raise deferred
        return self.stats


def _original(packet):
    """A new receipt or extended deadline alone cannot revive the same source fact."""
    p = packet["payload"]
    return (packet["entity_id"], parse_timestamp(packet["source_time"]), p["kind"],
            p.get("reason"), p.get("price_cny_unadjusted"), _fingerprint(p["board"]) if "board" in p else None,
            _fingerprint(p["trade_detail"]) if "trade_detail" in p else None)


def refresh_source(db, policy, fetch, *, clock=None, events=(), inactive=(), _resume=None, _hint=None, _sweep=None,
                   _auction=None):
    """Run once under the caller's writer lock. The adapter owns I/O and hard timeouts.

    fetch(route, entities) returns actual v0 receipts. A primary event subscription
    may also supply its current receipts before the shared planner allocates lanes.
    """
    _check(db.exists() and callable(fetch), "缺有效盘中批次或已授权采集入口")
    try:
        cycle = _Round(db, policy, clock or (lambda: datetime.now(timezone.utc)), _resume)
        independent = {_source_id(cycle.permit[key][k]) for key in ("clock_policy", "market_roster")
                       if key in cycle.permit for k in ("source", "upstream")}
        origins = [*cycle.routes.values(), policy.get("subscription", {})]
        _check(not any(_source_id(v) in independent for pair in origins for v in pair.values()),
               "行情来源不得复用独立校时或核对名册的上游")
        try:
            return cycle.run(fetch=fetch, events=events, inactive=inactive, hint=_hint, sweep=_sweep, auction=_auction)
        finally:
            cycle.resume.discard_trials()
    except RequestPending:
        # The scheduler persists the reader's actual due time across restarts.
        raise
    except (KeyError, OSError, TypeError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("主动采集参数或回包不符") from exc


def refresh_local(db, policy, inbox, *, clock=None):
    """One local pass. The caller supplies only files and explicitly approved controls."""
    _check(db.exists() and "basic" not in policy, "需要先导入有效盘中批次，基础原表须由采集入口处理")
    try:
        return _Round(db, policy, clock or (lambda: datetime.now(timezone.utc))).run(inbox)
    except (KeyError, OSError, TypeError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("本机调度参数或到件目录不符") from exc


def public_refresh(db, now, demo):
    if demo or not db.exists():
        return None
    with _transaction(db, now) as (con, _):
        record = _latest(con)
        if record:
            return last_refresh(con, record, _decode(record)[1], now)
    return None
