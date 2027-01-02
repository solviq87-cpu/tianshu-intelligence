"""Local owner authentication. No credential is stored in the business database."""

from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from .facts import _utc

_ACTIONS = {"shadow_approve", "shadow_reject", "shadow_rollback", "tracking",
            "notice_bind", "notice_unbind", "notice_pause", "notice_resume", "notice_send", "notice_auto", "notice_receipt"}
_UNAVAILABLE = "本人身份配置缺失、损坏或与本机库不匹配，请检查私有目录"
_REJECTED = "本人验证未通过，凭据可能无效、已到期或已撤销"


class _Denied(Exception):
    """Authentication failed. Commit the audit entry but never echo inputs."""


def _require(ok):
    if not ok:
        raise _Denied()


def private_uid():
    """Fail before asking for secrets or opening private collection files."""
    if not callable(getattr(os, "geteuid", None)) or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("本机不支持所需的私有文件权限校验。请使用支持 POSIX 权限的个人目录，"
                         "在 Windows 上可用已配置的 WSL 内部 Linux 主目录。")
    return os.geteuid()


def _paths(db, create=False):
    uid = private_uid()
    original = Path(db)
    path = Path(os.path.abspath(original))
    if original.is_symlink() or original.resolve() != path or path.parent.name == "credentials":
        raise ValueError(_UNAVAILABLE)
    if path.exists():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid
                or info.st_mode & 0o077):
            raise ValueError(_UNAVAILABLE)
    store = path.parent / "credentials" / (path.name + ".owner.sqlite")
    marker = path.parent / "runtime" / (path.name + ".owner-bound")
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for folder in (path.parent, store.parent, marker.parent):
        if create and folder != path.parent:
            folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise ValueError(_UNAVAILABLE)
        if folder.exists():
            info = folder.lstat()
            mask = 0o077 if folder == store.parent else 0o022
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & mask:
                raise ValueError(_UNAVAILABLE)
    for file in (store, marker):
        if file.is_symlink():
            raise ValueError(_UNAVAILABLE)
        if file.exists():
            info = file.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError(_UNAVAILABLE)
    return path, store, marker


@contextmanager
def _private_file(path, content=b""):
    """Undo only this initialization's exclusive creation if it fails."""
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        try:
            stream.write(content)
            stream.flush()
            os.fsync(fd)
            yield
        except BaseException:
            # Keep the descriptor open for comparison. Never remove a
            # pre-existing binding or a replacement at the same path.
            with suppress(FileNotFoundError):
                if os.path.samestat(os.fstat(fd), path.lstat()):
                    path.unlink()
            raise


def _new_password(password):
    if (not isinstance(password, str) or password.isspace()
            or len(password) < 15 or len(password.encode()) > 1024):
        raise ValueError("新口令至少需要 15 个字符，最长 1024 字节")


def _derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def _digest(secret):
    _require(isinstance(secret, str) and re.fullmatch("[A-Za-z0-9_-]{43}", secret))
    return hashlib.sha256(secret.encode()).digest()


def _connect(store):
    return sqlite3.connect(store.as_uri() + "?mode=rw", uri=True)


def _identity(con, path, marker):
    rows = con.execute("SELECT owner,binding,salt,password,recovery FROM identity").fetchall()
    if (len(rows) != 1 or rows[0][1] != str(path) or rows[0][0] != marker.read_text(encoding="ascii")
            or not re.fullmatch("[a-f0-9]{32}", rows[0][0])
            or not all(isinstance(x, bytes) for x in rows[0][2:])
            or [len(x) for x in rows[0][2:]] != [16, 32, 32]):
        raise ValueError(_UNAVAILABLE)
    return rows[0]


@contextmanager
def _checked_storage():
    try:
        yield
    except (OSError, sqlite3.Error, UnicodeError, TypeError, RuntimeError) as exc:
        raise ValueError(_UNAVAILABLE) from exc


def configured(db):
    """Only a genuinely new path is unconfigured. A partial installation fails closed."""
    with _checked_storage():
        path, store, marker = _paths(db)
        if not store.exists() and not marker.exists():
            return False
        with closing(_connect(store)) as con:
            _identity(con, path, marker)
            con.execute("SELECT digest FROM tokens LIMIT 0")
            con.execute("SELECT operation FROM audit LIMIT 0")
            return True


def _initial_paths(db):
    path, store, marker = _paths(db, create=True)
    if store.exists() or marker.exists():
        raise ValueError("已存在本人身份或绑定标记，不能重复初始化")
    if marker.parent.stat().st_mode & 0o077:
        raise ValueError("首次初始化的 runtime 目录须仅本人可用，请核对私有目录权限")
    return path, store, marker


def prepare_initialization(db):
    """Check actual directory modes before prompting. Do not create any identity files."""
    with _checked_storage():
        _initial_paths(db)


def initialize(db, password, now):
    """Explicit one-time setup. The caller shows recovery material on the owner TTY only."""
    _new_password(password)
    instant = _utc(now)
    with _checked_storage():
        path, store, marker = _initial_paths(db)
        owner, salt, recovery = secrets.token_hex(16), secrets.token_bytes(16), secrets.token_urlsafe(32)
        with (_private_file(marker, owner.encode()), _private_file(store),
              closing(_connect(store)) as con, con):
            con.execute("BEGIN IMMEDIATE")
            con.execute("""CREATE TABLE identity(
                owner TEXT PRIMARY KEY,binding TEXT NOT NULL,salt BLOB NOT NULL,
                password BLOB NOT NULL,recovery BLOB NOT NULL)""")
            con.execute("""CREATE TABLE tokens(
                digest BLOB PRIMARY KEY,kind TEXT NOT NULL,issued TEXT NOT NULL,expires TEXT NOT NULL,
                used TEXT,device_id TEXT,device TEXT,action TEXT,target TEXT)""")
            con.execute("""CREATE TABLE audit(
                at TEXT NOT NULL,operation TEXT NOT NULL,success INTEGER NOT NULL,
                device_id TEXT,action TEXT,target TEXT)""")
            con.execute("INSERT INTO identity VALUES(?,?,?,?,?)",
                        (owner, str(path), salt, _derive(password, salt), _digest(recovery)))
            con.execute("INSERT INTO audit VALUES(?,?,1,NULL,NULL,NULL)", (instant, "initialize"))
        return recovery


@contextmanager
def _access(db, now, operation):
    with _checked_storage():
        path, store, marker = _paths(db)
        instant = _utc(now)
        with closing(_connect(store)) as con, con:
            con.execute("BEGIN IMMEDIATE")
            owner = _identity(con, path, marker)
            # Once expired, even a later clock rollback cannot revive a token.
            con.execute("UPDATE tokens SET used=? WHERE used IS NULL AND expires<=?", (instant, instant))
            context = {"device_id": None, "action": None, "target": None}
            success = True
            try:
                yield con, owner, context
            except _Denied:
                success = False
            if operation != "authenticate" or not success:
                con.execute("INSERT INTO audit VALUES(?,?,?,?,?,?)",
                            (instant, operation, int(success), context["device_id"],
                             context["action"], context["target"]))
        if not success:
            raise ValueError(_REJECTED)


def _verify(identity, password):
    _require(isinstance(password, str) and len(password.encode()) <= 1024
             and secrets.compare_digest(_derive(password, identity[2]), identity[3]))


def verify_owner(db, password, now):
    with _access(db, now, "verify_owner") as (_, owner, _):
        _verify(owner, password)
        return owner[0]


def recovery_revision(db):
    """The owner ID survives recovery, but the random salt is replaced atomically."""
    with _checked_storage():
        path, store, marker = _paths(db)
        with closing(_connect(store)) as con:
            identity, _, salt, _, _ = _identity(con, path, marker)
            return hashlib.sha256(identity.encode("ascii") + salt).digest()


def _issue(con, kind, now, lifetime, context, device=None):
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO tokens VALUES(?,?,?,?,NULL,?,?,?,?)",
                (_digest(token), kind, _utc(now), _utc(now + lifetime), context["device_id"],
                 device, context["action"], context["target"]))
    return token


def _token(con, kind, value, now, context):
    digest = _digest(value)
    row = con.execute("""SELECT device_id,device,action,target FROM tokens
        WHERE digest=? AND kind=? AND used IS NULL AND issued<=? AND expires>?""",
                      (digest, kind, _utc(now), _utc(now))).fetchone()
    _require(row)
    context["device_id"] = row[0]
    if kind != "session":
        con.execute("UPDATE tokens SET used=? WHERE digest=?", (_utc(now), digest))
    return row


def pairing_code(db, password, device, now):
    with _access(db, now, "pairing_code") as (con, owner, context):
        _verify(owner, password)
        _require(isinstance(device, str) and device.strip() == device and device.isprintable()
                 and 1 <= len(device) <= 80)
        context["device_id"] = secrets.token_hex(16)
        return _issue(con, "pair", now, timedelta(minutes=5), context, device)


def session_lifetime(trusted=False):
    _require(type(trusted) is bool)
    return timedelta(days=14) if trusted else timedelta(hours=12)


TRUSTED_SCOPES = ("desktop-v1","phone-v1")
DEVICE_LIFETIME = timedelta(days=365)
_ROTATE = timedelta(days=7)


def pair(db, code, now, *, trusted=False, scope=None):
    lifetime = session_lifetime(trusted)
    _require(scope is None or (scope in TRUSTED_SCOPES and trusted))
    with _access(db, now, "pair") as (con, _, context):
        _, device, _, _ = _token(con, "pair", code, now, context)
        if scope:
            context["action"] = scope
            lifetime = DEVICE_LIFETIME
        return _issue(con, "session", now, lifetime, context, device)


def authenticate(db, session, now):
    with _access(db, now, "authenticate") as (con, _, context):
        return _browser(con,session,now,context,None)[0]


def _browser(con, session, now, context, scope):
    digest = _digest(session)
    stamp = _utc(now)
    row = con.execute("""SELECT device_id,device,action,issued,expires,target,digest FROM tokens
        WHERE kind='session' AND used IS NULL AND issued<=? AND expires>?
        AND (digest=? OR (action=? AND substr(target,1,64)=?))""",
        (stamp, stamp, digest, scope, digest.hex())).fetchone()
    _require(row)
    ident, label, action, issued, expires, pending, stored = row
    context["device_id"] = ident
    _require(action is None or (scope in TRUSTED_SCOPES and action == scope))
    if stored != digest:
        # The browser returned its replacement. Commit only after delivery.
        _require(scope in TRUSTED_SCOPES and action==scope and pending[64:65]==":" and pending[65:]<=stamp)
        issued, expires = stamp, _utc(now+DEVICE_LIFETIME)
        con.execute("UPDATE tokens SET digest=?,issued=?,expires=?,target=NULL WHERE digest=?",
                    (digest,issued,expires,stored))
        pending = None
    return ident, label, action, issued, expires, pending


def session_info(db, session, now, *, scope=None):
    with _access(db, now, "authenticate") as (con, _, context):
        ident, label, mode, issued, expiry, pending = _browser(con,session,now,context,scope)
        info = dict(state="paired", device=label, expires_at=expiry)
        legacy = scope in TRUSTED_SCOPES and (
            datetime.fromisoformat(expiry)-datetime.fromisoformat(issued)==session_lifetime(True))
        if mode in TRUSTED_SCOPES or legacy:
            info.update(renewable=True, renew_due=(legacy or issued<=_utc(now-_ROTATE)) and
                        (not pending or pending[65:]<=_utc(now-timedelta(minutes=5))),
                        view_id=hashlib.sha256(("view:"+ident).encode()).hexdigest())
        return info


def renew_device(db, session, now, scope):
    _require(scope in TRUSTED_SCOPES)
    with _access(db, now, "renew_device") as (con, _, context):
        _, _, mode, issued, expires, pending = _browser(con,session,now,context,scope)
        if mode is None:
            _require(datetime.fromisoformat(expires)-datetime.fromisoformat(issued)==session_lifetime(True))
        elif datetime.fromisoformat(expires)-datetime.fromisoformat(issued)==DEVICE_LIFETIME and issued>_utc(now-_ROTATE):
            return None
        if pending and pending[65:]>_utc(now-timedelta(minutes=5)):
            return None
        replacement = secrets.token_urlsafe(32)
        con.execute("UPDATE tokens SET action=?,target=? WHERE digest=?",
                    (scope,_digest(replacement).hex()+":"+_utc(now), _digest(session)))
        return replacement


def logout(db, session, now, *, scope=None):
    with _access(db, now, "logout") as (con, _, context):
        _browser(con,session,now,context,scope)
        con.execute("UPDATE tokens SET used=? WHERE digest=?", (_utc(now), _digest(session)))


def devices(db, password, now):
    with _access(db, now, "devices") as (con, owner, _):
        _verify(owner, password)
        rows = con.execute("""SELECT device_id,device,expires,used,kind,action FROM tokens
                            WHERE kind='session' OR (kind='pair' AND used IS NULL) ORDER BY rowid DESC""")
        return [dict(device_id=key, device=name, expires_at=expires, revoked=used is not None,
                     pending=kind == "pair", trust={"phone-v1":"私网手机","desktop-v1":"本人电脑"}.get(mode))
                for key, name, expires, used, kind, mode in rows]


def revoke(db, password, device_id, now):
    with _access(db, now, "revoke") as (con, owner, context):
        _verify(owner, password)
        _require(isinstance(device_id, str) and re.fullmatch("[a-f0-9]{32}", device_id))
        context["device_id"] = device_id
        changed = con.execute("UPDATE tokens SET used=? WHERE device_id=? AND used IS NULL",
                              (_utc(now), device_id))
        _require(changed.rowcount == 1)


def recover(db, recovery, new_password, now):
    """Replace the password and recovery secret. Invalidate all pending grants and sessions."""
    _new_password(new_password)
    with _access(db, now, "recover") as (con, owner, _):
        _require(secrets.compare_digest(_digest(recovery), owner[4]))
        _require(not secrets.compare_digest(_derive(new_password, owner[2]), owner[3]))
        salt, replacement = secrets.token_bytes(16), secrets.token_urlsafe(32)
        con.execute("UPDATE identity SET salt=?,password=?,recovery=?",
                    (salt, _derive(new_password, salt), _digest(replacement)))
        con.execute("UPDATE tokens SET used=? WHERE used IS NULL", (_utc(now),))
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='notice_binding'").fetchone():
            con.execute("DELETE FROM notice_binding")
        return replacement


def _scope(action, target, context):
    _require(action in _ACTIONS and isinstance(target, str) and re.fullmatch("[a-f0-9]{64}", target))
    context.update(action=action, target=target)


def challenge(db, password, action, target, now):
    with _access(db, now, "challenge") as (con, owner, context):
        _verify(owner, password)
        _scope(action, target, context)
        return _issue(con, "confirmation", now, timedelta(minutes=5), context)


@contextmanager
def _confirmed(db, code, action, target, now):
    """Keep a vault-only change and its confirmation under the same lock."""
    with _access(db, now, "consume_confirmation") as (con, owner, context):
        _scope(action, target, context)
        _, _, expected, bound = _token(con, "confirmation", code, now, context)
        _require(expected == action and secrets.compare_digest(bound, target))
        yield con, owner[0]


def consume_confirmation(db, code, action, target, now):
    """Consume in the separate identity store, even if a business update later fails."""
    with _confirmed(db, code, action, target, now) as (_, identity):
        return identity


def audit(db, password, now):
    with _access(db, now, "audit") as (con, owner, _):
        _verify(owner, password)
        rows = con.execute("SELECT at,operation,success,device_id,action,target FROM audit ORDER BY rowid DESC")
        return [dict(at=at, operation=op, success=bool(ok), device_id=device, action=action, target=target)
                for at, op, ok, device, action, target in rows]
