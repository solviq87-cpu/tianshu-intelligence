"""Local workstation. Private delivery requires a separate interactive owner command."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns
import os

from contracts.observation import parse_timestamp
from tools.verify_daily import _load
from .archive import backup, save
from . import maintenance, scheduler
from .operations import batch_guard, writer
from .pipeline import analyze
from .events import ingest_events
from .tracking import save_tracking
from .session_store import ingest_session
from .refresh import refresh_local
from .web import serve
from .study import save_study
from .owner_cli import owner_command, confirm_tracking
from .shadow_cli import shadow_arguments, shadow_command

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path("private/tianshu.sqlite")


def ingest(db, snapshot, reference, authorization=None, *, demo=False, required_bytes=None, day_file=None):
    start = perf_counter_ns()
    if day_file is None:
        data = _load(snapshot)
        if not isinstance(data, dict) or (data.get("mode") == "synthetic") != demo:
            raise ValueError("样例和私有行情必须使用各自入口")
        ref, permit = _load(reference), _load(authorization) if authorization else None
    else:
        if demo:
            raise ValueError("原件不能用于样例入口")
        from .closing_rows import offline_day
        data, ref, permit = offline_day(snapshot, reference, authorization, day_file)
    loaded = perf_counter_ns()
    now = datetime.now(timezone.utc)
    run = analyze(data, ref, now, permit, db=db)
    analyzed = perf_counter_ns()
    with batch_guard(db, "run", run, now, required_bytes=required_bytes) as state:
        stamp = datetime.now(timezone.utc)

        checked = stamp

        def check_permission():
            nonlocal checked
            current = datetime.now(timezone.utc)
            if not now <= checked <= current < parse_timestamp(permit["valid_until"]):
                action = "历史回放" if run["mode"] == "historical" else "日线"
                raise ValueError(action + "许可已到期或本机时钟回拨，暂停新增留档")
            checked = current

        save(db, run, stamp, check_permission=None if demo else check_permission)
    finished = perf_counter_ns()
    maintenance.timings(db, {"load": [(loaded-start)/1e6], "analyze": [(analyzed-loaded)/1e6],
                             "archive": [(finished-analyzed)/1e6]}, demo=demo)
    result = {"complete": "复核既有留档", "resume": "续批完成", "new": "已核对并留档"}[state]
    if day_file is not None:
        from collections import Counter
        counts = Counter(row["status"] for row in run["rows"])
        mode = "当日日线" if run["mode"] == "daily" else "历史回放"
        print(f"{mode}，仅限本批名册。原判符合 {counts['eligible']}，拦截 {counts['blocked']}，"
              f"观察 {counts['observe']}，未达 {counts['no_match']}，停牌或无成交 {len(run.get('excluded', []))}。")
    print(f"{run['trade_date']} {result} {len(run['rows'])} 只证券。未发送通知。", flush=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="天枢智策 · 日线工作台")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="启动合成样例，数据隔离")
    demo.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    view = commands.add_parser("serve", help="本机查看私有留档")
    view.add_argument("--research-spec", type=Path, help="只读加载本人历史研究清单，限复盘查看")
    for cmd in (view, demo):
        cmd.add_argument("--port", type=int, default=3000)
    process = commands.add_parser("run", help="核对授权快照、运行规则并冻结收盘记录")
    for field in ("snapshot", "reference", "authorization"):
        process.add_argument(field, type=Path)
    process.add_argument("--day-file", type=Path, help="离线核验一份通达信日线 JSON 或 BaoStock 日线 CSV，首参改用日线补证包")
    session = commands.add_parser("session", help="核对并留存授权盘中快照，不连接行情源")
    session.add_argument("snapshot", type=Path)
    session.add_argument("authorization", type=Path)
    events = commands.add_parser("events", help="追加当时可知的获准事件及相关更正")
    events.add_argument("snapshot", type=Path)
    events.add_argument("authorization", type=Path)
    track = commands.add_parser("track", help="本人在本机申报持仓或变更关注和价格提醒")
    track.add_argument("declaration", type=Path)
    refresh = commands.add_parser("refresh", help="按批准预算接收本机盘中到件，单轮处理")
    refresh.add_argument("policy", type=Path)
    refresh.add_argument("inbox", type=Path)
    study = commands.add_parser("study", help="按原判和获准交易条件冻结后验、模拟和因子评价")
    study.add_argument("specification", type=Path)
    study.add_argument("authorization", type=Path)
    train = commands.add_parser("train", help="按另行许可的本机历史重算研究模型")
    train.add_argument("authorization", type=Path)
    train.add_argument("destination", type=Path)
    owner = commands.add_parser("owner", help="在本人交互终端管理身份、配对设备、撤权与恢复")
    owner.add_argument("operation", choices=("init", "pair", "devices", "revoke", "recover", "audit"))
    from .notice_cli import arguments as notice_arguments
    notice = notice_arguments(commands)
    from . import mobile
    phone = mobile.arguments(commands)
    shadow = shadow_arguments(commands)
    schedule = scheduler.arguments(commands)
    for cmd in (schedule, view, process, session, events, track, refresh, study, train, owner, shadow, notice, phone):
        cmd.add_argument("--db", type=Path, default=DEFAULT_DB)
    for cmd in (process, session, view, schedule):
        cmd.add_argument("--required-bytes", type=int, help="本机所需最少可用字节数")
    maintenance.arguments(commands, DEFAULT_DB)
    copy = commands.add_parser("backup", help="备份或恢复到全新路径")
    copy.add_argument("source", type=Path)
    copy.add_argument("destination", type=Path)
    research = commands.add_parser("history-research", help="当前时点研究已存日线，导出本机只读工作台")
    research.add_argument("spec", type=Path)
    research.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "demo":
            # The momentum explanation differs from pre-#107 frozen examples.
            # Keep the previous demo untouched for a same-directory rollback.
            db = ROOT / "runtime" / "synthetic-v2-momentum.sqlite"
            examples = ROOT / "examples"
            ingest(db, examples / "synthetic.json", examples / "reference.json", demo=True)
            serve(db, args.host, args.port, demo=True)
        elif args.command == "history-research":
            from .history_research import export
            export(args.spec, args.destination)
        elif args.command == "schedule":
            scheduler.execute(args)
        elif args.command == "run":
            ingest(args.db, args.snapshot, args.reference, args.authorization,
                   required_bytes=args.required_bytes, day_file=args.day_file)
        elif args.command == "serve":
            serve(args.db, "127.0.0.1", args.port, demo=False, required_bytes=args.required_bytes,
                  research_spec=args.research_spec)
        elif args.command == "mobile":
            mobile.execute(args)
        elif args.command == "train":
            from .frontier_cli import write_models
            days, models = write_models(args.db, _load(args.authorization), args.destination)
            print(f"已按 {days} 个交易日生成 {models} 份私有研究模型，未切换任何规则。")
        elif args.command == "study":
            key, added, counts = save_study(args.db, _load(args.specification), _load(args.authorization),
                                            datetime.now(timezone.utc))
            print(("已留存" if added else "复用已有") + f"学习报告 {key}")
            print(f"后验 {counts['total']} 条，成熟 {counts['mature']}，可模拟 {counts['simulated']}。"
                  "研究不修改原判、正式权重或通知。")
        elif args.command == "shadow":
            shadow_command(args)
        elif args.command == "notice":
            from .notice_cli import execute as notice_command
            notice_command(args)
        elif args.command == "owner":
            owner_command(args.db, args.operation)
        elif args.command == "track":
            change = _load(args.declaration)
            confirm_tracking(args.db, change)
            with writer(args.db):
                added = save_tracking(args.db, change, datetime.now(timezone.utc))
            print("本人申报已留档。" if added else "已有相同记录，未重复变更。")
        elif args.command == "events":
            data = _load(args.snapshot)
            if not isinstance(data, dict) or data.get("mode") == "synthetic":
                raise ValueError("样例事件不可写入私有留档")
            with writer(args.db):
                count = ingest_events(args.db, data, _load(args.authorization), datetime.now(timezone.utc))
            print(f"新增 {count} 条关联事件。原判定保留，未发送通知。")
        elif args.command == "refresh":
            with writer(args.db):
                stats = refresh_local(args.db, _load(args.policy), args.inbox)
            print(f"本机已留存 {stats['accepted']} 条观测，拒收 {stats['rejected']}，"
                  f"忽略 {stats['discarded']}，超时取消 {stats['cancelled']}。未发送外部请求。")
        elif args.command == "session":
            payload, rights = _load(args.snapshot), _load(args.authorization)
            started = perf_counter_ns()
            added = ingest_session(args.db, payload, rights, datetime.now(timezone.utc),
                                   guarded=True, required_bytes=args.required_bytes)
            maintenance.timings(args.db, {"session": [(perf_counter_ns()-started)/1e6]})
            print(("盘中观测已留档" if added else "既有盘中观测未重复写入") + "。资格与失效请查看盘中筛选，未发送通知。")
        elif args.command == "backup":
            args.destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            backup(args.source, args.destination)
            print("留档副本已校验。原库保持不变。")
        else:
            maintenance.execute(args)
    except ValueError as exc:
        parser.exit(1, (str(exc) if not str(exc).isascii() else "格式或时间校验失败") + "\n")
    except (OSError, ArithmeticError, RecursionError):
        parser.exit(1, "无法处理，请检查文件、权限、输入格式和端口。\n")
    except EOFError:
        parser.exit(1, "已取消本机确认。\n")
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
