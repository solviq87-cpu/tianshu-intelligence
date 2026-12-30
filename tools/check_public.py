"""Read staged blobs or a fixed Git tree locally. No uploads, edits or disclosure of matched text."""

import hashlib
import os
import re
import subprocess
import sys


# Recognize only the unchanged, previously tracked reference decks.
_DECKS = {
    b"docs/architecture-v1.0.pptx": "26671789897354d862a7dfd2aad6b24d59dc6b8c470477c2cc31bc0a5793658a",
    b"docs/architecture-review-89-layout-fixed.pptx": "db399a61c806ce45325f2ba8eb01a8aa1bdda9f5b5789a5f5cbed7d484421008",
}
_PRIVATE = re.compile(
    rb"(?:^|/)(?:private|runtime|secrets?|credentials?|logs?|data|\.ssh)(?:/|$)"
    rb"|(?:^|/)(?:\.env(?!\.example$)(?:\..*)?|\.netrc|id_(?:rsa|ed25519)|"
    rb"\.?(?:secrets?|credentials?|accounts?|api[_-]?key|token|password)(?:\..*)?)$"
    rb"|\.(?:key|pem|p12|pfx|db|sqlite3?|tsb|log)(?:[-.].*)?$|\.lock$", re.I)
_KEY = r"(?:api[_-]?key|(?:app|client)[_-]?secret|(?:access_|refresh_|tenant_access_)?token|secret|password|passwd)"
_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|(?:https?|ssh)://[^\s/:]+:[^\s/]+@"
    r"|/bot/v2/hook/[\w-]+|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\b(?:ou_[a-z0-9]{32}|cli_[a-z0-9]{16})\b"
    r"|\b(?:bearer|basic)\s+[a-z0-9._~+/-]{8,}"
    rf"""|(?<![a-z0-9]){_KEY}['"]?\s*[:=]\s*['"][^\s'"]+['"]""", re.I)
_SETTING = re.compile(rf"""(?<![a-z0-9]){_KEY}['"]?[ \t]*[:=][ \t]*[^\s'"<>$]""", re.I)
_LOG = re.compile(r"(?im)^\s*\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d[^\n]*\b(?:INFO|WARN(?:ING)?|ERROR|DEBUG|CRITICAL)\b"
                  r"""|["'](?:level|levelname)["']\s*:\s*["'](?:INFO|WARN(?:ING)?|ERROR|DEBUG|CRITICAL)["']""")
_SHARES = re.compile(r"""(?:quantity|shares|sellable|持仓数量|持仓股数|可卖数量)['"]?\s*[:=]\s*['"]?\d""", re.I)
_COST = re.compile(r"""(?:cost(?:_price)?|avg_cost|成本价|持仓成本)['"]?\s*[:=]\s*['"]?\d""", re.I)
_TABLE = re.compile(r"""(?im)^(?=["'\w -]+[,，\t])(?=.*(?:code|symbol|entity_id|证券代码|股票代码))"""
                    r"(?=.*(?:quantity|shares|sellable|持仓数量|持仓股数|可卖数量))"
                    r"(?=.*(?:cost|成本价|持仓成本))")
_LITERAL_COST = re.compile(r"""['"](?:cost|cost_price|avg_cost|成本价|持仓成本)['"]\s*:\s*['"]?\d""", re.I)


def _git(*args):
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1",
               GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(["git", "-c", "core.fsmonitor=false", *args], env=env, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


def _reason(path, oid):
    if _PRIVATE.search(path.replace(b"\\", b"/")):
        return "私有路径"
    raw = _git("cat-file", "blob", oid)
    if path in _DECKS and hashlib.sha256(raw).hexdigest() == _DECKS[path]:
        return None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "需人工核对的文件"
    if "\0" in text or path in _DECKS:
        return "需人工核对的文件"
    # Only the exact, deliberately invalid literals of the offline transport fixture.
    if path == b"tests/test_feishu.py":
        text = text.replace('"synthetic-bearer"', '""').replace('"offline+only&not=a:credential"', '""')
    code = path.endswith((b".py", b".js"))
    if _CREDENTIAL.search(text) or not code and _SETTING.search(text):
        return "疑似凭据"
    if _LOG.search(text):
        return "疑似运行日志"
    cost = _LITERAL_COST if code else _COST
    if _TABLE.search(text) or (_SHARES.search(text) and cost.search(text)):
        return "疑似持仓记录"
    return None


def main(args):
    if args and not (len(args) == 2 and args[0] == "--tree" and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", args[1])):
        print("用法 python3 -I -B tools/check_public.py [--tree 完整提交或树对象编号]", file=sys.stderr)
        return 2
    try:
        listing = (_git("ls-tree", "--full-tree", "-rz", args[1]) if args else
                   _git("ls-files", "--stage", "--full-name", "-z", "--", ":/"))
        if not listing.endswith(b"\0"):
            raise ValueError
        blocked = False
        for index, entry in enumerate(listing[:-1].split(b"\0"), 1):
            meta, path = entry.split(b"\t", 1)
            mode, middle, last = meta.split()
            if mode not in (b"100644", b"100755") or (middle != b"blob" if args else last != b"0"):
                reason = "非普通文件或暂存冲突"
            else:
                reason = _reason(path, last if args else middle)
            if reason:
                print(f"阻止公开提交 · 第 {index} 项 · {reason}", file=sys.stderr)
                blocked = True
        if blocked:
            return 1
    except (OSError, subprocess.CalledProcessError, ValueError):
        print("未能完整读取本地 Git 对象，停止检查", file=sys.stderr)
        return 2
    print("未命中公开提交拦截规则，仍须人工核对内容与许可。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
