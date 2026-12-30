"""One checked event to one new private recipient. No transport retries."""
from datetime import timedelta
from decimal import Decimal
import json
import re
import secrets

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK
from . import feishu, owner
from .batch import _read
from .journal import _checked_runs, _transaction, _utc
from .events import check_events, event_holds
from .evidence import project_evidence
from .notice_binding import TOPICS, QuotaReached, private_policy, protect_claim
from . import notice_topics
from .notice_log import append_step
from .notice_queue import window_jobs
from .outbox import _LABELS, _transition, capture_reviews, check_outbox, linked_change
from .facts import _check, _fingerprint
from .pipeline import _authorize
from .review import apply_linkage


def _event(con, selection):
    day, entity, version = selection
    if isinstance(entity, str) and notice_topics.TOPIC_ID.fullmatch(entity):
        record = notice_topics.find(con, selection)
        _check(record and type(version) is int and version > 0, "没有对应的可选通知版本")
        return record
    _check(isinstance(entity, str) and STOCK.fullmatch(entity) and type(version) is int and version > 0,
           "请指定证券市场、代码及通知版本")
    record = con.execute("""SELECT s.run_id,s.signal_id,e.id,e.kind,e.digest,e.known_at,v.expires_at,v.expired,
        (SELECT max(version) FROM notice_events WHERE signal=s.id),d.state,d.channel
        FROM signals s JOIN reviews v ON v.signal=s.id JOIN notice_events e ON e.signal=s.id
        LEFT JOIN notice_status d ON d.event=e.id
        WHERE s.mode='daily' AND s.trade_date=? AND s.entity_id=? AND e.version=?""", selection).fetchone()
    _check(record, "没有对应的正式日线待审版本")
    return record


def _local(stamp):
    return parse_timestamp(stamp).astimezone(CHINA).strftime("%H:%M:%S")


def _window_sources(con, run, window, event, kind, origin, now):
    """Use the collector's grant and original evidence, including cross-day corrections."""
    scope = window["terms"]
    grant = scope["daily"]
    _check(run["batch_id"] == grant["batch_id"] and run["authorization_ref"] == grant["evidence_ref"]
           and _utc(run["authorization_until"]) == _utc(grant["valid_until"]), "日线许可已变化")
    ref, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
    calendar, master = json.loads(run["session_evidence"], parse_float=Decimal)
    permit = dict(grant, trade_date=scope["day"], calendar=calendar, master=master)
    _authorize(data, ref, permit, scope["day"], now, parse_timestamp(run["as_of"]))
    if kind == "learning":
        raw, = con.execute("""SELECT s.frozen FROM notice_topics t JOIN study_reports s ON t.origin=s.id
                              WHERE t.event=?""", (event,)).fetchone()
        _check(_fingerprint(json.loads(raw)["authorization"]) == scope["study"], "学习日报许可已变化")
    if origin or kind == "official":
        if origin:
            raw, article = con.execute("""SELECT authorization,record FROM news_events
                                        WHERE mode='daily' AND signal_id=? AND event_id=?""",
                                      (origin["signal_id"], origin["event_id"])).fetchone()
        else:
            raw, article = con.execute("""SELECT e.authorization,e.record FROM notice_topics t
                                        JOIN news_events e ON t.origin=e.digest WHERE t.event=?""",
                                      (event,)).fetchone()
        _check(window["at"] < _utc(json.loads(article)["received_time"]), "公告实收早于本次授权或与授权同刻")
        rights = json.loads(raw)
        # check_events has already bound this date to the original article's
        # signal. Its later correction can affect today's opportunity.
        del rights["trade_date"]
        _check(rights == scope["events"], "公告许可不属于本次采集范围")


def _new_close(run, entity, kind, start):
    """Late assembly cannot turn an old quote or an old check into a new receipt."""
    rows = run["rows"]
    if kind == "selection":
        rows = [row for row in rows if row["entity_id"] == entity]
    for row in rows:
        benchmark = row.get("benchmark_clock", {}).get("received_time", run["benchmark_received"])
        _check(start < _utc(row["received_time"]) and start < _utc(benchmark),
               "收盘实收或独立核价不在本次自动授权之后")


def _review(con, selection, app, recipient, db, now, *, claimed=False, window=None, fresh=False):
    """Bind the visible text, frozen evidence, owner, channel and validity window."""
    day, entity, version = selection
    instant = _utc(now)
    capture_reviews(con, instant)
    steps = check_outbox(con)
    check_events(con)
    run_id, signal, event, kind, digest, known, end, expired, last, state, channel = _event(con, selection)
    origin = None
    if kind != "selection" and kind not in TOPICS:
        origin = linked_change(con, signal, digest, known)
        _check(origin, "缺少对应事件原件，无法派发变更")
        end = min(end, origin["valid_until"])
        expired = expired or "expired" in steps.get(event, {})
    _check(not expired and known <= instant < end and day == now.astimezone(CHINA).date().isoformat(),
           "仅允许当日有效窗口内的原记录，过期不补发")
    allowed = ("派发中",) if claimed else (None,) if fresh else (None, "已入队")
    _check(last == version and state in allowed and kind != "review",
           "通知已处理、已变更或仍须复核，不得重新派发")
    policy = private_policy(db, signal, version, app, recipient, now)
    _check(not channel or policy["channel"] == channel, "已入队目标与本人绑定不符")
    if not claimed:
        protect_claim(db, policy, now, window=window)
    used, = con.execute("SELECT COUNT(*) FROM notice_status WHERE attempt_day=?", (day,)).fetchone()
    if used - int(claimed) >= policy["daily_limit"]:
        raise QuotaReached("当日本人核准额度已用完")
    run, = _checked_runs(con, run_id)
    if window:
        scope = window["terms"]
        queued = steps.get(event, {}).get("queued")
        _check(queued and window["at"] < known <= queued[0] <= instant < scope["end"]
               and day == scope["day"] and kind in scope["kinds"] and policy["revision"] == scope["revision"],
               "该版本不在本次自动派发范围内")
    apply_linkage(con, [run], run_id)
    _check(run["mode"] == "daily" and run.get("authorization_ref") and run.get("frozen_inputs")
           and run.get("session_evidence") and run.get("benchmark_source"),
           "正式日线核对依据不足，不可外发")
    _check(run.get("authorization_until") and end <= _utc(run["authorization_until"]),
           "原日线缺少覆盖本次通知的许可期限，不可外发")
    if window:
        _window_sources(con, run, window, event, kind, origin, now)
    project_evidence(run)
    if window and kind in ("selection", "closing", "plan"):
        _new_close(run, entity, kind, window["at"])
    if kind in TOPICS:
        body, source = notice_topics.content(con, run, run_id, event, signal, kind, known, policy, now)
        text = (f"天枢智策 · {TOPICS[kind]} · 第 {version} 版\n{day} · {body}\n"
                f"记录 {_local(known)} · 有效至 {_local(end)}（北京时间）\n仅供本人核对，以本机原件及最新风险为准。")
        target = _fingerprint([event, signal, version, digest, text, end, policy])
        return dict(target=target, text=text, policy=policy, event=event, end=end, known=known, source=source)
    hold = event_holds(con, now).get(signal)
    _check((kind in ("selection", "recovery") and not hold)
           or (kind in ("risk", "correction", "withdrawal") and hold == "block"),
           "最新风险与该通知不符")
    row, = [r for r in run["rows"] if r["signal_id"] == signal and r["entity_id"] == entity]
    if kind in ("selection", "recovery"):
        _check(not row.get("risk_stop"), "盘中硬风险未解除，不派发机会")
    if window and kind in ("selection", "recovery"):
        _check(not row.get("sector_warnings"), "板块联动风险尚待本人复核，不自动派发机会")
        _check(not row.get("session_warning"), "盘中风险或证据冲突尚待本人复核，不自动派发机会")
    _check(row["status"] == "eligible" and row["notification"] == "待审核"
           and all(state == "clear" for _, state, _ in row["risk"]),
           "原资格或必要风险未核实")
    _check(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", row["price"]), "原判价格无法用于通知")
    exchange, _, digits = entity.split(":")
    # Use only the allowlisted fields below. No private names, untrusted titles,
    # links, free-form reasons, account data, positions or user-supplied message.
    reason = {"selection": "原日线组合通过，原判市场、板块和公告风险已核。",
              "recovery": "关联风险解除，请重新核对原判。本条不构成新的入选。",
              "risk": "出现已确认风险，原机会暂停。",
              "correction": "关联风险有更正，原机会仍暂停。",
              "withdrawal": "原文撤回，关联风险仍未解除。"}[kind]
    if kind in ("selection", "recovery"):
        warnings = []
        if row.get("sector_warnings"):
            warnings.append("板块转弱或梯队证据冲突")
        if row.get("session_warning"):
            warnings.append("盘中风险或证据冲突")
        if warnings:
            reason = "原日线组合曾通过。" + "，".join(warnings) + "，复核前暂停沿用机会。"
    text = (f"天枢智策 · {_LABELS[kind]} · 第 {version} 版\n"
            f"{exchange} {digits} · {day} · 原判 {_local(run['as_of'])} · 收盘 {row['price']} 元\n"
            f"{reason}\n变更时点 {_local(known)} · 原窗口截止 {_local(end)}（北京时间）\n"
            "详情以本机原记录及最新风险为准。仅供研究。")
    target = _fingerprint([event, signal, version, digest, row["snapshot_id"], text, end, policy])
    return dict(target=target, text=text, policy=policy, event=event, end=end, known=known,
                source=origin["published_at"] if origin else _utc(row["source_time"]))


def preview(db, selection, app, recipient, now):
    with _transaction(db, now) as (con, _):
        return _review(con, selection, app, recipient, db, now)


def _confirmed(con, db, selection, app, recipient, target, now, window=None):
    record = _review(con, selection, app, recipient, db, now, window=window)
    _check(record["target"] == target, "原件、授权、通道或正文已改变，请重新核对")
    return record


def dispatch(db, selection, app, recipient, secret, target, confirmation, clock):
    """Consume an owner confirmation before either network call, claim before send."""
    return _deliver(db, selection, app, recipient, secret, clock, target=target, confirmation=confirmation)


def pending(db, after=None, window=None):
    if not db.exists():
        _check(not after, "自动派发期间原件已变化")
        return 0, []
    with _read(db) as con:
        return window_jobs(con, after, window)


def _deliver(db, selection, app, recipient, secret, clock, *, target=None, confirmation=None,
             window=None, event=None, guard=None):
    before = guard if window else clock
    approved = before()
    if window:
        expected_owner = window["terms"]["owner_ref"]
    else:
        expected_owner = _fingerprint(owner.consume_confirmation(db, confirmation, "notice_send", target, approved))
    with _transaction(db, approved) as (con, _):
        if window:
            # A stale, superseded, quiet or out-of-scope version stays local.
            # Never pick up a previous manual approval or failed authentication.
            try:
                record = _review(con, selection, app, recipient, db, approved, window=window, fresh=True)
            except QuotaReached:
                raise
            except ValueError:
                return None
            _check(record["event"] == event, "待审版本已变更")
            target = record["target"]
        else:
            record = _confirmed(con, db, selection, app, recipient, target, approved)
        policy = record["policy"]
        _check(expected_owner == policy["owner_ref"], "本人绑定已改变")
        signal, version = policy["signal_id"], policy["version"]
        _check(_transition(con, signal, version, "approve", approved, policy) == "已入队", "该通知不可入队")

    # Credentials are transient. Token failure precedes reservation; a subsequent
    # attempt requires a fresh owner confirmation, even for the same event.
    deadline = min(parse_timestamp(record["end"]), parse_timestamp(policy["dispatch_until"]),
                   approved + timedelta(minutes=5))
    evidence = {}
    if window:
        scope = window["terms"]
        deadline = min(deadline, parse_timestamp(scope["end"]))
        evidence = dict(window=_fingerprint(scope), window_at=window["at"], window_end=scope["end"])
        checked = before()
        _check(approved <= checked < deadline and private_policy(db, signal, version, app, recipient, checked) == policy,
               "本人许可或通道已变化，未请求令牌")
        _check(before() < deadline, "核对期间许可已失效，未请求令牌")
    token = feishu.authenticate(app, secret)
    witness = secrets.token_hex(10)
    uuid = _fingerprint(["tianshu", signal, version, policy["channel"]])[:48]
    message = record["text"] + "\n本人实收核对码 " + witness + "（仅在本人终端输入）"
    reserved = before()
    with _transaction(db, reserved) as (con, _):
        _check(approved <= reserved < deadline, "授权已失效或时钟回拨，未派发")
        _confirmed(con, db, selection, app, recipient, target, reserved, window)
        _check(_transition(con, signal, version, "claim", reserved, policy) == "本次占用", "没有本次派发权")
        protect_claim(db, policy, reserved, reserve=True, window=window)
        append_step(con, record["event"], "reserved", reserved, dict(
            approved_at=_utc(approved), owner_ref=policy["owner_ref"], channel=policy["channel"],
            target=target, channel_revision=policy["revision"], source_at=record["source"],
            confirmed_at=record["known"], witness=_fingerprint([target, witness]),
            message_digest=_fingerprint(message), uuid=uuid, **evidence))

    # An ambiguous result, a process exit or a failed final transaction must
    # leave the durable reservation in place. Never call the transport twice.
    recheck = before()
    with _transaction(db, recheck) as (con, _):
        latest = _review(con, selection, app, recipient, db, recheck, claimed=True, window=window)
        _check(latest["target"] == target, "派发前资格已变更，已占用，不重试")
        # Release the archive writer before waiting for the vault or terminal.
        # data_version compares commits by other connections on this same handle.
        generation = con.execute("PRAGMA data_version").fetchone()
        con.commit()
        verified = before()
        _check(reserved <= recheck <= verified < deadline, "派发前时钟异常或授权已过期，已占用，不重试")
        _check(private_policy(db, signal, version, app, recipient, verified) == policy,
               "派发前通道授权已变更，已占用，不重试")
        checked = before()
        _check(generation == con.execute("PRAGMA data_version").fetchone(),
               "派发前留档已变更，已占用，不重试")
    started = clock()
    _check(verified <= checked <= started < deadline, "派发前许可已失效或已进入静默，已占用，不重试")
    result = feishu.send_text(token, recipient, message, uuid)
    finished = clock()
    _check(finished >= started, "回执时钟回拨，保留原占用，禁止重派")
    with _transaction(db, finished) as (con, _):
        state = _transition(con, signal, version, result["operation"], finished)
        append_step(con, record["event"], "outcome", finished, result | dict(started_at=_utc(started)))
        check_outbox(con)
    return state


def receipt_target(selection, witness):
    _check(isinstance(witness, str) and re.fullmatch(r"[a-f0-9]{20}", witness), "实收核对码无效")
    return _fingerprint([*selection, witness])


def confirm_receipt(db, selection, witness, confirmation, now):
    """Proof of personal confirmation. This is not a server delivery timestamp."""
    ident = owner.consume_confirmation(db, confirmation, "notice_receipt", receipt_target(selection, witness), now)
    with _transaction(db, now) as (con, _):
        steps = check_outbox(con) or {}
        _, signal, event, _, _, _, _, _, _, state, channel = _event(con, selection)
        trace = steps.get(event, {})
        _check(state in ("派发中", "网关受理", "状态未知") and "reserved" in trace, "此版本无可核对的派发")
        data = trace["reserved"][1]
        _check(_fingerprint(ident) == data["owner_ref"] and secrets.compare_digest(
               data["witness"], _fingerprint([data["target"], witness])), "本人或版本与实收证据不符")
        if state == "派发中":
            _transition(con, signal, selection[2], "unknown", now)
            append_step(con, event, "outcome", now, dict(operation="unknown", started_at=None))
        proof = dict(signal_id=signal, version=selection[2], owner_confirmed=True,
                     channel=channel, reference=data["witness"])
        _transition(con, signal, selection[2], "receipt", now, proof=proof)
        append_step(con, event, "receipt", now, dict(confirmed_by=_fingerprint(ident)))
        check_outbox(con)
