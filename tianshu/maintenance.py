"""Local maintenance entry points. No telemetry or remote storage."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from .bundle import create_bundle, restore_bundle
from .background import schedule_status
from .operations import _read, distribution, operations_status, record_timings, verify_archive
from .notice_log import measurements
from .session_store import public_session


def timings(db, samples, *, demo=False):
    # Measuring a committed batch cannot undo it or turn success into failure.
    try:
        record_timings(db, samples, datetime.now(timezone.utc), demo=demo)
    except (OSError, ValueError):
        print("原批次已保存，本次本机耗时未能另行记录。", file=sys.stderr)


def refresh_status(db, now, demo):
    """Clock display must not re-analyse the current session or scan archives."""
    from .facts import _scheduled_closure
    from tools.verify_daily import CHINA
    return dict(closed_day=_scheduled_closure(now.astimezone(CHINA).date()),
                schedule=None if demo else schedule_status(Path(db)))


def status(db, now, demo, required_bytes=None):
    session = public_session(db, now, demo)
    report = operations_status(db, demo=demo, session=session, required_bytes=required_bytes)
    if demo:
        report.pop("capacity")
    elif scheduled := schedule_status(Path(db)):
        report["schedule"] = scheduled
    if not demo and Path(db).exists():
        with _read(db) as con:
            for stage, samples in measurements(con, now).items():
                report["stages"][stage] = distribution(samples)
    report["mode"] = (session or {}).get("mode")
    report["clock_state"] = (session or {}).get("time_proof", {}).get("state")
    report["unavailable"] = (session or {}).get("unavailable")
    return report


def arguments(commands, default):
    summary = commands.add_parser("status", help="查看本地批次、容量和已测阶段耗时")
    audit = commands.add_parser("verify", help="只读核验业务库结构、留档及关联状态")
    package = commands.add_parser("pack", help="校验并压缩私有业务库到新文件，不含设备身份")
    restore = commands.add_parser("unpack", help="在指定容量上限内核验并恢复到新路径")
    for command in (summary, audit):
        command.add_argument("--db", type=Path, default=default)
    summary.add_argument("--required-bytes", type=int, help="本次需要的可用字节数")
    for command in (package, restore):
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
        command.add_argument("--reserve-bytes", type=int, default=0, help="额外保留的可用字节数")
    restore.add_argument("--max-bytes", type=int, required=True, help="允许解压的业务库字节上限")


def execute(args):
    if args.command == "status":
        data = status(args.db, datetime.now(timezone.utc), False, args.required_bytes)
        if data["capacity"]["enough"] is False:
            print("可用空间低于指定需求，请先核对容量。", file=sys.stderr)
    elif args.command == "verify":
        data = verify_archive(args.db)
    elif args.command == "pack":
        data = create_bundle(args.source, args.destination, reserve_bytes=args.reserve_bytes)
    elif args.command == "unpack":
        data = restore_bundle(args.source, args.destination, max_bytes=args.max_bytes,
                              reserve_bytes=args.reserve_bytes)
    else:
        raise ValueError("未知本机维护命令")
    print(json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False))
