"""Private lifecycle of the one scheduler. No system service or PID signalling."""
import json
import os
import secrets

from .facts import _check, _utc
from .collection import decode, private_read, runtime, _replace


_JOBS = ("session", "close", "events", "study", "observation", "briefs")
_CONDITIONS = ("capacity", "closed", "pause", "waiting", "finished")
_STATES = {"closed", "waiting", "conflict", "timeout", "rate_limit", "unavailable",
           "rejected", "prepared", "observed", "partial", "new", "resume", "complete", "events"}


def _job_status(key, job):
    """Old receipts have no stage. Never expose provider details or exception text."""
    result = dict(state=job["state"], at=_utc(job["at"]))
    if key == "close" and job.get("stage") in ("context", "archive", "daily", "daily_inputs",
                                                "reference", "decision"):
        result["stage"] = job["stage"]
    return result


def _file(db, kind):
    return runtime(db, create=False) / (db.name + "." + kind)


def _requested(db, token):
    try:
        return private_read(_file(db, "stop")) == token
    except FileNotFoundError:
        return False


def _live(db, token):
    import fcntl
    lock = db.with_name("." + db.name + ".scheduler.lock")
    if private_read(lock) != token:
        return False
    with lock.open("rb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return f.read() == token
        return False


def request_stop(db):
    try:
        record = decode(private_read(_file(db, "worker")))
        token = record["token"].encode("ascii")
        _check(record["state"] == "running" and len(token) == 32 and _live(db, token),
               "没有可确认的运行中调度")
        # A delayed request cannot stop a different instance, even after restart.
        _replace(_file(db, "stop"), token)
    except (OSError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("无法确认本库的调度实例") from exc


def schedule_status(db):
    try:
        if os.name != "posix" or not (db.parent / "runtime" / (db.name + ".worker")).exists():
            return None
        record = decode(private_read(_file(db, "worker")))
        state = record["state"]
        _check(state in ("running", "stopped", "failed"), "调度状态异常")
        if state == "running":
            token = record["token"].encode("ascii")
            if len(token) != 32 or not _live(db, token):
                state = "unknown"
            elif _requested(db, token):
                state = "stopping"
        jobs = {}
        for key in _JOBS:
            job = record["jobs"].get(key)
            if job and job["state"] in _STATES:
                jobs[key] = _job_status(key, job)
        wake = record.get("next_at")
        condition = record.get("condition")
        return dict(state=state, jobs=jobs, checked_at=_utc(record["checked_at"]),
                    condition=condition if state == "running" and condition in _CONDITIONS else None,
                    next_at=_utc(wake) if wake and state == "running" else None)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return dict(state="unknown", jobs={}, checked_at=None, next_at=None)


class Worker:
    """Held strictly inside the database's scheduler lock."""
    def __init__(self, db, fd, ready):
        self.db, self.fd, self.ready = db, fd, ready
        self.token = secrets.token_hex(16).encode()
        self.record = dict(token=self.token.decode(), jobs={})

    def __enter__(self):
        return self

    @property
    def started(self):
        return "state" in self.record

    def __exit__(self, kind, *args):
        if self.started:
            state = "stopped" if kind in (None, KeyboardInterrupt) or self.stopping() else "failed"
            self._save(state, None)

    def _save(self, state, wake):
        self.record.update(state=state, next_at=wake)
        _replace(_file(self.db, "worker"), json.dumps(self.record).encode())

    def start(self, now):
        if self.started:
            return
        os.ftruncate(self.fd, 0)
        os.write(self.fd, self.token)
        self.record.update(checked_at=_utc(now))
        self._save("running", None)
        if self.ready:
            self.ready()

    def stopping(self):
        return _requested(self.db, self.token)

    def update(self, now, wake, result):
        for key in _JOBS:
            if key in result:
                job = result[key]
                self.record["jobs"][key] = _job_status(key, job)
        self.record.update(checked_at=_utc(now), condition=result.get("state"))
        self._save("running", _utc(wake))


def launch(action):
    """Called only by the single-threaded CLI after interactive owner verification."""
    _check(os.name == "posix" and hasattr(os, "fork"), "本机不支持脱离终端运行")
    read, write = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        os.close(read)
        os.close(write)
        raise
    if pid:
        os.close(write)
        try:
            if os.read(read, 1) == b"1":
                return pid
            os.waitpid(pid, 0)
            raise ValueError("后台调度未启动，请检查许可、配置、时钟、容量、恢复记录及单实例锁")
        finally:
            os.close(read)

    def acknowledge():
        os.write(write, b"1")
        os.close(write)

    code = 1
    try:
        os.setsid()
        os.umask(0o077)
        with open(os.devnull, "r+b") as devnull:
            for fd in range(3):
                os.dup2(devnull.fileno(), fd)
        os.closerange(3, write)
        os.closerange(write + 1, os.sysconf("SC_OPEN_MAX"))
        action(acknowledge)
        code = 0
    finally:
        os._exit(code)
