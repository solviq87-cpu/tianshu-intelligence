"""Owner-local research preferences. Never write holdings or signal tables."""
import json
import os
import re
import stat
import tempfile

from .owner import _paths


def preferences(db, change=None):
    import fcntl
    path, _, marker = _paths(db)
    target = marker.parent / (path.name + ".research-watch.json")
    directory = os.open(marker.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX if change else fcntl.LOCK_SH)
        codes = set()
        if target.is_symlink():
            raise ValueError()
        if target.exists():
            info = target.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 1000000):
                raise ValueError()
            saved = json.loads(target.read_bytes())
            if not isinstance(saved, list) or not all(isinstance(s, str) and
                    re.fullmatch(r"[0-9]{6}[.](SH|SZ|BJ)", s) for s in saved):
                raise ValueError()
            codes.update(saved)
        if change:
            code, selected = change
            if not re.fullmatch(r"[0-9]{6}[.](SH|SZ|BJ)", code) or type(selected) is not bool:
                raise ValueError()
            (codes.add if selected else codes.discard)(code)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as fp:
                try:
                    fp.write(json.dumps(sorted(codes)).encode())
                    fp.flush()
                    os.fsync(fp.fileno())
                    os.replace(fp.name, target)
                    os.fsync(directory)
                finally:
                    if os.path.exists(fp.name):
                        os.unlink(fp.name)
        return sorted(codes)
    finally:
        os.close(directory)


def licensed(db, stocks):
    """Local preference may change cadence only within an existing permitted roster."""
    try:
        codes = preferences(db)
    except (ValueError, OSError, RecursionError):
        return set()
    return {key for code in codes if (key := code[-2:] + ":stock:" + code[:6]) in stocks}
