"""Owner-only terminal operations. Never accept secrets in command-line arguments."""
from datetime import datetime, timezone
from getpass import GetPassWarning, getpass
import sys
import warnings

from . import owner
from .facts import _fingerprint


def now():
    return datetime.now(timezone.utc)


def _terminal():
    if not (sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()):
        raise ValueError("须在本人本机交互终端操作，不接受管道、日志或重定向")


def read_secret(prompt):
    _terminal()
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            return getpass(prompt)
        except (GetPassWarning, EOFError, OSError) as exc:
            raise ValueError("无法安全读取，请使用支持隐藏输入的终端") from exc


def _new_password():
    first = read_secret("新口令（至少 15 个字符）　")
    if first != read_secret("再次输入新口令　"):
        raise ValueError("两次输入不一致")
    return first


def verify(db):
    return owner.verify_owner(db, read_secret("请输入本人口令　"), now())


def confirm_tracking(db, data):
    _terminal()
    if not isinstance(data, dict) or data.get("confirmed") is not True or data.get("mode") == "synthetic":
        raise ValueError("缺少本人确认的变更")
    # Local display only. Do not display arbitrary strings or private reference values.
    from .tracking import _validate
    _validate(data, now(), by_date="signal_id" not in data)
    print("核对本机申报", data["name"], data["entity_id"], data["effective_at"])
    if "watch" in data:
        watch = data["watch"]
        print("关注" if watch["active"] else "取消关注", "上穿", watch["above"], "下穿", watch["below"])
        if policy := watch.get("reentry"):
            print("盘中同向重入需冷却", policy["cooldown_seconds"], "秒，反向价差至少", policy["hysteresis_cny"], "元")
        elif watch["above"] is not None or watch["below"] is not None:
            print("未设置实测重入参数，同日同向不重复提醒，穿越已设的反向阈值后另计。")
    if "position" in data:
        pos = data["position"]
        print("状态", {"held": "持有", "closed": "已平仓", "unknown": "待核"}[pos["status"]],
              "单位成本", pos["cost"], "股数", pos["quantity"], "可卖", pos["sellable"])
    key = _fingerprint(data)
    code = owner.challenge(db, read_secret("确认以上内容后输入本人口令，取消请中断　"),
                           "tracking", key, now())
    owner.consume_confirmation(db, code, "tracking", _fingerprint(data), now())


def owner_command(db, operation):
    _terminal()
    if operation == "init":
        owner.prepare_initialization(db)
    if operation in ("init", "recover"):
        recovery = read_secret("原恢复码　") if operation == "recover" else None
        password = _new_password()
        replacement = (owner.initialize(db, password, now()) if recovery is None
                       else owner.recover(db, recovery, password, now()))
        print("本人身份已生效。一次性恢复码仅显示一次，请另行离线保管，勿发给任何人。")
        print(replacement)
        return
    password = read_secret("请输入本人口令　")
    if operation == "pair":
        code = owner.pairing_code(db, password, input("设备备注　"), now())
        print("配对码 5 分钟内仅可使用一次。仅在本人电脑本机页面或已核对证书和地址的本人手机工作台输入。")
        print(code)
    elif operation in ("devices", "revoke"):
        devices = owner.devices(db, password, now())
        if not devices:
            print("没有设备记录。")
            return
        for i, d in enumerate(devices, 1):
            state = "已失效" if d["revoked"] else "待配对" if d["pending"] else "已配对"
            print(i, d["device"], d.get("trust") or "普通设备", state, "凭证截至", d["expires_at"])
        if operation == "revoke":
            choice = input("输入要撤销的设备序号，留空取消　")
            if not choice:
                return
            if not choice.isdecimal() or len(choice) > 9 or not 1 <= int(choice) <= len(devices):
                raise ValueError("设备序号无效")
            owner.revoke(db, password, devices[int(choice)-1]["device_id"], now())
            print("设备授权已撤销。")
    elif operation == "audit":
        names = {"initialize": "新建身份", "verify_owner": "本人核验", "pairing_code": "生成配对码",
                 "pair": "配对", "revoke": "撤销", "devices": "查看设备", "recover": "恢复",
                 "authenticate": "访问", "challenge": "敏感操作核验", "consume_confirmation": "使用确认",
                 "audit": "查看记录", "logout": "退出", "renew_device": "可信设备续期"}
        for entry in owner.audit(db, password, now()):
            print(entry["at"], names.get(entry["operation"], "身份操作"), "成功" if entry["success"] else "失败")
