"""Local owner actions. Private delivery is off unless explicitly authorised."""
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from threading import Event, Thread

from contracts.observation import parse_timestamp
from tools.verify_daily import STOCK, _load
from . import owner
from .collection_state import decode, private_read
from .delivery import _deliver, confirm_receipt, dispatch, pending, preview, receipt_target
from .notice_binding import TOPICS, active_binding, binding_terms, channel_id, replace_binding, window_terms
from .notice_queue import _LABELS
from .notice_topics import TOPIC_ID
from .owner_cli import _terminal, now, read_secret, verify
from .facts import _check, _fingerprint, _utc


def arguments(commands):
    command = commands.add_parser("notice", help="本人在本机终端核对私密通道及单条通知")
    verbs = command.add_subparsers(dest="operation", required=True)
    verbs.add_parser("configure", help="交互核对本人私聊授权，不发送")
    verbs.add_parser("bind", help="核对新的本人私聊和转发许可").add_argument("policy", type=Path)
    verbs.add_parser("status", help="核对本人绑定与暂停状态，不显示接收地址")
    verbs.add_parser("pause", help="暂停本人通道并使旧授权失效")
    verbs.add_parser("resume", help="恢复本人通道，派发仍需重新授权")
    verbs.add_parser("unbind", help="撤销绑定与未使用的通道授权")
    for verb, help_text in (("send", "核对并授权单条发送"), ("receipt", "凭对应消息内的核对码确认本人实收")):
        entry = verbs.add_parser(verb, help=help_text)
        entry.add_argument("trade_date")
        entry.add_argument("entity_id", help="证券身份或本人通知页的可选摘要编号")
        entry.add_argument("version", type=int)
    return command


def _consent(db, action, target, phrase):
    _check(input(f"确认请完整输入“{phrase}”　") == phrase, "未确认，操作已取消")
    return owner.challenge(db, read_secret("请再次输入本人口令　"), action, target, now())


def _destination():
    return read_secret("新自建应用标识（隐藏）　"), read_secret("本人在该应用中的 Open ID（隐藏）　")


def _permission(path):
    raw = private_read(path)
    stat = Path(path).lstat()
    return raw, stat.st_dev, stat.st_ino, stat.st_ctime_ns


def _drain(db, window, after, guard, clock, wake, stop, app, recipient, secret):
    """One consumer of the original queue. Coalesce wake-ups, never retry a job."""
    remaining = window["terms"]["limit"]

    def ready_to_send():
        return guard(sending=True)

    try:
        while remaining:
            ready = wake.wait(1)
            if stop.is_set():
                return
            guard()
            if not ready:
                continue
            wake.clear()
            after, jobs = pending(db, after, window)
            for event, selection in jobs:
                state = _deliver(db, selection, app, recipient, secret, clock,
                                 window=window, event=event, guard=ready_to_send)
                if state is None:
                    continue
                remaining -= 1
                _check(state == "网关受理", "需本人核对派发结果")
                if not remaining:
                    break
        print("本次自动派发已达到上限，网关受理仍须本人核对实收。", flush=True)
    except Exception:
        # Neither transport errors nor a lost terminal may leak private data
        # or bring down collection. An interrupted reservation stays occupied.
        if not stop.is_set():
            with suppress(OSError, ValueError):
                _terminal()
                print("自动派发已停止。请核对本人授权和通知记录，结果未知不重派。", flush=True)


@contextmanager
def authorize_window(db, path, plan, clock, active, *, fresh=None):
    """Foreground only. A policy file alone is never authority to dispatch."""
    _terminal()
    _check(active(), "采集配置或许可已变更")
    last = clock()
    current = active_binding(db, last)
    permission = _permission(path)
    terms = window_terms(decode(permission[0]), current, plan, last)
    deadline = parse_timestamp(terms["end"])
    app, recipient = _destination()
    _check(channel_id(app, recipient) == current["channel"], "目的地与本人绑定不符")
    labels = _LABELS | TOPICS
    print("限本次前台进程、本日当前采集批次，接收人已核对")
    print("只处理核准后新到的有效记录", "、".join(labels[k] for k in terms["kinds"]))
    print("本次上限", terms["limit"], "与逐条发送共享每日上限", current["daily_limit"],
          "静默时段（北京时间）", current["quiet_hours"], "截止（UTC）", terms["end"])
    print("请核实转发许可和免费余量。撤销本人私聊、撤走本次授权文件或停止调度可终止后续派发。")
    secret = read_secret("新应用密钥（仅本次前台运行使用，隐藏）　")
    target = _fingerprint(terms)
    code = _consent(db, "notice_auto", target, "仅授权本批本日零费用自动发给本人")
    wake, stop = Event(), Event()

    def guard(*, sending=False):
        nonlocal last
        at = clock()
        _check(not stop.is_set() and last <= at < deadline, "自动派发已停止或时钟已回拨")
        binding = active_binding(db, at)
        _terminal()
        _check(binding and binding["revision"] == terms["revision"] and active()
               and _permission(path) == permission, "私密通道、本人许可或采集资料已改变")
        if sending:
            _check(_fingerprint(plan) == terms["profile"] and (fresh is None or fresh()),
                   "本次采集资料或最新风险尚未核实")
        last = clock()
        _check(not stop.is_set() and at <= last < deadline, "自动派发许可已过期或时钟已回拨")
        return last

    approved = guard()
    identity = owner.consume_confirmation(db, code, "notice_auto", target, approved)
    _check(_fingerprint(identity) == terms["owner_ref"], "本人绑定已改变")
    window = dict(terms=terms, at=_utc(approved))
    after, _ = pending(db)
    worker = Thread(target=_drain, args=(db, window, after, guard, clock, wake, stop, app, recipient, secret))
    try:
        worker.start()
        del app, recipient, secret, code
        yield wake.set
    finally:
        stop.set()
        wake.set()
        if worker.ident is not None:
            worker.join()


def _draft(value):
    """Only non-sensitive preferences. No identity, permission, sender or command."""
    from datetime import datetime
    import re
    _check(len(value) <= 256 and value.isascii(), "草稿格式无效")
    version, end, limit, quiet, topics = value.split("/")
    _check(version == "TS1" and re.fullmatch(r"[1-9]\d{0,15}",limit)
           and int(limit) < 2**53 and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d",end),
           "草稿时间或限额无效")
    datetime.fromisoformat(end)
    ranges = [item.split("-") for item in quiet.split(",")] if quiet else []
    names = topics.split(",") if topics else []
    _check(all(len(pair)==2 and pair[0]!=pair[1] and
               all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in pair) for pair in ranges)
           and len(set(names))==len(names) and set(names)<=set(TOPICS), "静默时段或订阅不符")
    return dict(valid_until=end+":00+08:00", daily_limit=int(limit), quiet_hours=ranges, topics=names)


def _interactive_terms():
    print("只配置本人新建应用，不需要应用密钥，不发送消息。编辑前须单独撤销旧绑定。")
    flags = {"new_owner_only_app": "应用为全新且仅限本人私聊",
             "private_delivery_allowed": "原始数据许可允许经飞书私密转发",
             "no_added_cost": "已核实零新增费用"}
    for label in flags.values():
        _check(input(label + "，确认请输入 是　") == "是", "未确认，已取消")
    evidence = read_secret("许可依据编号（隐藏，不要输入密钥）　")
    until = input("粘贴网页草稿，或输入截止时间 年-月-日T时:分:秒+08:00　").strip()
    if until.startswith("TS1/"):
        return dict.fromkeys(flags, True) | dict(evidence_ref=evidence) | _draft(until)
    limit = input("每日上限（正整数）　").strip()
    _check(limit.isdecimal() and len(limit) <= 16, "每日上限无效")
    quiet = [s.split("-") for s in input("静默时段，如 22:00-08:00，多段用空格隔开，无则回车　").split()]
    topics = [key for key, name in TOPICS.items() if input(name + "，订阅请输入 是，默认关闭　") == "是"]
    return dict.fromkeys(flags, True) | dict(evidence_ref=evidence, valid_until=until,
        daily_limit=int(limit), quiet_hours=quiet, topics=topics)


def execute(args):
    db = args.db
    _terminal()
    verify(db)
    op = args.operation
    if op in ("status", "pause", "resume"):
        from .notice_binding import set_paused
        binding = active_binding(db, now(), include_paused=True)
        if not binding:
            print("本机未绑定有效私聊。")
            return
        paused = bool(binding.get("paused"))
        print("本机绑定已暂停" if paused else "本机绑定有效，自动派发须另行授权",
              "到期（UTC）", binding["valid_until"], "每日上限", binding["daily_limit"])
        if op == "status":
            return
        stop = op == "pause"
        _check(stop != paused, "已经处于所选状态")
        if not stop:
            print("仅限原发送端。旧端状态不明或迁移未核对时，请取消。")
        phrase = "暂停本人私聊" if stop else "确认原端唯一并恢复本人私聊"
        code = _consent(db, "notice_" + op, binding["revision"], phrase)
        set_paused(db, binding["revision"], stop, code, now())
        print("已暂停，已在途的请求请核对记录。" if stop else "已恢复绑定，旧授权失效，未启用发送。")
        return
    if op in ("configure", "bind"):
        if op == "configure":
            _check(not active_binding(db, now(), include_paused=True), "已有有效绑定，编辑请先单独撤销")
            policy = _interactive_terms()
        else:
            policy = _load(args.policy)
        app, recipient = _destination()
        _check(recipient == read_secret("再次输入本人的 Open ID　"), "收件人不一致")
        terms = binding_terms(policy, app, recipient, now())
        print("仅限本人新私聊，", "每日上限", terms["daily_limit"],
              "静默时段（北京时间）", terms["quiet_hours"], "到期（UTC）", terms["valid_until"])
        print("可选通知", "、".join(TOPICS[key] for key in terms["topics"]) or "未订阅")
        print("须已确认真实数据允许经该平台私密转发且零新增费用。此操作不会发送消息。")
        code = _consent(db, "notice_bind", _fingerprint(terms), "仅绑定本人新私聊")
        replace_binding(db, policy, app, recipient, code, now())
        print("本人私聊已绑定。自动派发默认关闭，须另行核准。")
        return
    if op == "unbind":
        current = active_binding(db, now(), include_paused=True)
        _check(current, "没有有效的私密通道")
        code = _consent(db, "notice_unbind", current["revision"], "撤销本人私聊")
        replace_binding(db, None, None, None, code, now())
        print("本人私聊已撤销，原通知记录保留。")
        return
    selection = args.trade_date, args.entity_id, args.version
    if op == "receipt":
        _check((STOCK.fullmatch(args.entity_id) or TOPIC_ID.fullmatch(args.entity_id))
               and date.fromisoformat(args.trade_date).isoformat() == args.trade_date
               and args.version > 0, "请核对交易日、证券和版本")
        print("仅确认本人确已收到的消息", *selection)
        witness = read_secret("请输入本人私聊中该条消息的实收核对码　")
        code = _consent(db, "notice_receipt", receipt_target(selection, witness), "本人已实收此版本")
        confirm_receipt(db, selection, witness, code, now())
        print("已确认该版实收。确认时点不能证明网关送达时刻。")
        return
    _check(op == "send", "未知的本人操作")
    app, recipient = _destination()
    notice = preview(db, selection, app, recipient, now())
    print("将通过飞书发送至新绑定的本人私聊。")
    print(notice["text"])
    print("另附单条实收核对码。请先核实本人许可、转发权与当前可用免费额度。")
    secret = read_secret("新应用密钥（仅本次使用，隐藏）　")
    target = notice["target"]
    code = _consent(db, "notice_send", target, "仅授权本条零费用发给本人")
    print("本次状态", dispatch(db, selection, app, recipient, secret, target, code, now))
    print("受理仍待本人实收，结果未知不得重新派发。")
