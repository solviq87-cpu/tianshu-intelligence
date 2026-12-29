"""Terminal-only governance of an isolated shadow registry."""
from .owner import challenge
from .owner_cli import now, read_secret, verify
from .shadow import decide_shadow, propose_shadow, public_shadows, preview_decision, verify_shadow

_DECISIONS = {"approve": "批准", "reject": "拒绝", "rollback": "回退"}


def shadow_arguments(commands):
    parser = commands.add_parser("shadow", help="候选、独立复验与本人审批，只变更本机影子登记")
    actions = parser.add_subparsers(dest="operation", required=True)
    proposal = actions.add_parser("propose", help="登记一个已冻结因子")
    proposal.add_argument("report")
    proposal.add_argument("group")
    proposal.add_argument("factor")
    proposal.add_argument("horizon", type=int)
    check = actions.add_parser("verify", help="关联独立前向复验报告")
    check.add_argument("candidate")
    check.add_argument("report")
    actions.add_parser("list", help="查看候选与记录摘要")
    for action, label in _DECISIONS.items():
        actions.add_parser(action, help=label + "当前指定版本").add_argument("candidate")
    return parser


def _summary(entry):
    print(entry["candidate_id"])
    print(entry["group"], entry["name"], f"{entry['horizon']} 交易日", "原规则", entry["version"],
          entry["state"], "当前登记版本" if entry["active"] else "")
    print("前向实际记录", entry["days"], "复验覆盖", entry["verified_days"], "交易日")
    for field, name in (("initial", "原研究"), ("forward", "独立复验")):
        detail = entry[field]
        if detail:
            print(name, "正增益窗口", detail["positive_folds"], "/", detail["valid_folds"],
                  "净增益和压力净增益（百分点）", detail["gain_pct"], detail["stress_gain_pct"],
                  "窗口最小和最大值", detail["min_gain_pct"], detail["max_gain_pct"])
    for reason in entry["failures"]:
        print(reason)


def shadow_command(args):
    db, op = args.db, args.operation
    verify(db)
    if op == "propose":
        key = propose_shadow(db, args.report, args.group, args.factor, args.horizon, now())
        print("已核对影子候选", key)
        return
    if op == "verify":
        verify_shadow(db, args.candidate, args.report, now())
        print("已关联独立复验。是否具备审批条件请查看候选记录。")
        return
    if op == "list":
        entries = public_shadows(db, now(), False)
        for entry in entries:
            _summary(entry)
        if not entries:
            print("暂无影子候选。")
        return
    action = "shadow_" + op
    item, target = preview_decision(db, args.candidate, action, now())
    _summary(item)
    print("仅变更本机版本登记，不修改正式权重、不发布或部署。")
    if input(f"如本人确认，请输入“{_DECISIONS[op]}”　") != _DECISIONS[op]:
        print("未确认，登记保持不变。")
        return
    code = challenge(db, read_secret("请再次输入本人口令以确认本次操作　"), action, target, now())
    decide_shadow(db, args.candidate, action, code, now())
    print("已" + _DECISIONS[op] + "指定影子版本。")
