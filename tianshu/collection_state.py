"""Private files and deferrals shared by the scheduler's reader and its adapters."""

from contextlib import suppress
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import struct
import stat
from tempfile import NamedTemporaryFile

from tools.verify_daily import _reject_constant, _unique_object
from .facts import _check
from .owner import private_uid


# Shared wire contracts must not pull the active scheduler into archive readers.
_RECORD = struct.Struct("<5If2I")
BASIC = {"akshare-spot-em": "eastmoney", "tdx-tq-pricevol": "tdx"}
# Zjl is net active buying, not main inflow. fLianB is not the five-close ratio.
TQ_MORE = {
    "Zjl_HB": ("main_inflow_cny", "wan_cny", 10_000),
    "Ltsz": ("float_cap_cny", "yi_cny", 100_000_000),
    "Zsz": ("total_cap_cny", "yi_cny", 100_000_000),
    "fHSL": ("turnover_pct", "percent", 1),
}
HINTS = {"quote_hint": "ashareapi-quote", "breadth_hint": "ashareapi-changedist",
         "tickflow_hint": "tickflow-quotes"}
HINT_TIMEOUT_SECONDS = 1
HINT_DIRECT_MAX_SECONDS = 5
HINT_WINDOW = timedelta(seconds=HINT_TIMEOUT_SECONDS, milliseconds=250)  # include journal writes


def decode(raw):
    return json.loads(raw.decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant,
                      object_pairs_hook=_unique_object)


def private_read(path):
    uid = private_uid()
    path = Path(path).absolute()
    info = path.lstat()
    _check(path == path.resolve() and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
           and info.st_uid == uid and not info.st_mode & 0o077
           and not path.parent.stat().st_mode & 0o022, "采集配置和恢复记录须由本人私有保管")
    return path.read_bytes()


def _replace(path, raw):
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(f.name)


def runtime(db, *, create=True):
    uid = private_uid()
    folder = db.parent / "runtime"
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    _check(folder.absolute() == folder.resolve() and folder.stat().st_uid == uid
           and not folder.stat().st_mode & 0o077, "采集运行目录须仅本人可用")
    return folder


class TQMethodUnavailable(ConnectionRefusedError):
    """The local client explicitly lacks the optional closing method."""


class RequestPending(ConnectionRefusedError):
    """A scheduled wait for the next permitted request, not a failed batch."""
    def __init__(self, due, *, limited=False):
        super().__init__()
        self.due = due
        self.limited = limited
