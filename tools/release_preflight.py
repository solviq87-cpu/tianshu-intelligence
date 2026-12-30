"""Read-only artifact checks on a separate verifier. No release action or permission."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from zipfile import ZipFile, BadZipFile


def _require(condition):
    if not condition:
        raise ValueError("preflight rejected")


def _private(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    _require(path.is_absolute() and path.resolve() == path and kind(info.st_mode)
             and info.st_uid == os.geteuid() and not info.st_mode & 0o077
             and (directory or info.st_nlink == 1))


def _read(path):
    _private(path)
    with path.open("rb") as file:
        data = file.read(16385)
    _require(0 < len(data) <= 16384)
    return data


def _object(pairs):
    obj = dict(pairs)
    _require(len(pairs) == len(obj))
    return obj


def _stamp(value):
    _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value))
    return datetime.fromisoformat(value)


def _artifact(path, expected):
    _require(expected.keys() == {"commit", "sha256"} and re.fullmatch("[0-9a-f]{40}", expected["commit"])
             and re.fullmatch("[0-9a-f]{64}", expected["sha256"]))
    _require(stat.S_ISREG(path.lstat().st_mode))
    with path.open("rb") as src:
        _require(hashlib.file_digest(src, "sha256").hexdigest() == expected["sha256"])
        src.seek(0)
        with ZipFile(src) as z:
            _require(z.comment == expected["commit"].encode() and any(not i.is_dir() for i in z.infolist()))


def _verify(root, request, signature, package, rollback):
    node = json.loads(_read(root / "node.json"), object_pairs_hook=_object)
    signers = root / "allowed_signers"
    _require(re.fullmatch(rb"owner ssh-ed25519 [A-Za-z0-9+/]+=*\n?", _read(signers)))
    _read(signature)
    result = subprocess.run(
        ["/usr/bin/ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", "owner",
         "-n", "tianshu-preflight-v1", "-s", str(signature)],
        input=request, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=10, env={"LANG": "C"})
    _require(result.returncode == 0)
    grant = json.loads(request, object_pairs_hook=_object)
    _require(node.keys() == {"target", "rollback"} and grant.keys() ==
             {"target", "artifact", "rollback", "valid_from", "valid_until", "nonce"}
             and re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", node["target"])
             and grant["target"] == node["target"] and grant["rollback"] == node["rollback"]
             and grant["artifact"]["commit"] != grant["rollback"]["commit"]
             and re.fullmatch("[0-9a-f]{32}", grant["nonce"]))
    _artifact(package, grant["artifact"])
    _artifact(rollback, grant["rollback"])
    return grant


def rehearse(root, manifest, signature, package, rollback):
    """Consume a signed rehearsal once. The CLI never takes the trust root from its caller."""
    import fcntl

    _private(root, directory=True)
    journal = root / "checks.jsonl"
    _private(journal)
    # A missing journal is a fault, never an instruction to reset the nonce set.
    with journal.open("r+", encoding="ascii") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        spent, previous = set(), ""
        for line in log:
            _require(line.endswith("\n"))
            rec = json.loads(line, object_pairs_hook=_object)
            _require(rec.keys() == {"at", "request", "spent"} and rec["at"] >= previous
                     and re.fullmatch("[0-9a-f]{64}", rec["request"]))
            _stamp(rec["at"])
            previous = rec["at"]
            if rec["spent"] is not None:
                _require(re.fullmatch("[0-9a-f]{32}", rec["spent"]) and rec["spent"] not in spent)
                spent.add(rec["spent"])
        raw = b""
        nonce = None
        try:
            raw = _read(manifest)
            grant = _verify(root, raw, signature, package, rollback)
            now = datetime.now(timezone.utc)
            _require(_stamp(grant["valid_from"]) <= now < _stamp(grant["valid_until"])
                     and grant["nonce"] not in spent)
            nonce = grant["nonce"]
        finally:
            at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _require(at >= previous)
            log.seek(0, os.SEEK_END)
            log.write(json.dumps(dict(at=at, request=hashlib.sha256(raw).hexdigest(), spent=nonce)) + "\n")
            log.flush()
            os.fsync(log.fileno())


def main() -> int:
    if len(sys.argv) == 6 and sys.argv[1] == "--rehearse":
        try:
            import pwd
            root = Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".tianshu-preflight"
            rehearse(root, *(Path(p).absolute() for p in sys.argv[2:]))
        except (ImportError, OSError, AttributeError, ValueError, KeyError, TypeError,
                OverflowError, RecursionError, RuntimeError, BadZipFile, subprocess.SubprocessError):
            print("PREFLIGHT REJECTED", file=sys.stderr)
        else:
            print("OFFLINE PREFLIGHT OK (rehearsal only)")
    print("RELEASE DENIED: production release is disabled.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
