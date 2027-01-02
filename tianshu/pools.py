"""Read-only projections of existing decisions. A pool cannot grant eligibility.

Pool identities follow architecture v1.0 p18 and V6_BO/public/nova/market.js at
9afcee50a5de318aa48b6bfa10e152120ec534f1. Rule dependencies stay isolated:
an unavailable upstream is distinct from a completed empty projection.
"""

from decimal import Decimal
from fractions import Fraction

from contracts.observation import parse_timestamp
from .daily_patterns import analyze_patterns
from .movement import focus_reasons
from .pool_filters import relay_projections
from .pool_receipt import _member

__all__ = ["project_pools", "analyze_patterns"]


# An explicit dependency describes why a projection is not running. In
# particular, the daily five-rule ensemble is not the original ranked scan.
_DEPENDENCIES = {
    "系统精选": "缺原精选评分、完整初筛及可开资格，不能用日线组合分替代前三名",
    "量化发现": "同一批六条件，按命中数和涨幅排序，最多展示 50 只",
    "全部命中": "量化扫描按证券去重，保留每条命中依据",
    "全市场扫描": "缺全市场名册对账和原学习模型的涨停提升值",
    "十四条件": "本批至少六项、四连板否决，风险简称及不足 40 亿排除，展示前 12 只。未核旧四池并集范围",
    "盘中动量": "缺原盘中强势扫描的分时量价序列与触发凭据",
    "竞价共振": "缺原竞价共振结果及实际撮合依据，指示价不可替代",
    "封板前哨": "缺封板前预警的时序触发和撤销证据",
    "短线信号": "缺原短线观察窗口与确认记录",
    "异动轨迹": "只展示已记录的异动事件及状态",
    "重点跟踪": "按已核时序保留关注状态与进出理由",
    "趋势轨道": "温和、强势或 V 反通道，须通过主力、流通市值与波动检查",
    "洗盘观察": "缺原洗盘与出货区分所需的资金轨迹",
    "稳态上行": "按连续上涨天数、已有模型概率排序，限当前输入范围前 12 只",
    "小阳线": "近八根小阳、连续涨幅和波动检查，按市值偏好、最长连涨排序取前 15 只",
    "形态前沿": "缺原涨停前形态模型及校准依据，六类独立形态单列",
    "蓄势池": "缺原启动前观察条件及资金对应证据",
    "一进二": "缺首板次日的主线、封板质量和晋级筛选证据",
    "二进三": "复用连板接力的二板子集，不能用连板数代替入池判据",
    "连板接力": "缺原板块主线、市场高度与接力筛选结果",
    "补涨链": "缺同日龙头与补涨候选的联动证据",
    "涨停图谱": "仅收录具备完整收盘封板凭据的股票，单纯触板不计",
}


def _decisions(rows, group, n):
    for row in rows:
        facts = [r for r in row.get("patterns", []) if r["group"] == group]
        if len(facts) != n or len({r["name"] for r in facts}) != n:
            yield row, []
        else:
            yield row, facts


def _quant(rows, priors, at):
    hits, gaps = [], 0
    for row, facts in _decisions(rows, "量化", 6):
        if not facts or any(f["hit"] is None for f in facts):
            gaps += 1
        reasons = [f["name"] + "，" + "、".join(f["reasons"]) for f in facts if f["hit"] is True]
        if reasons:
            change = Fraction(row["price"]) / Fraction(row["prior"]) - 1
            count = len(reasons)
            parts = facts[0].get("score_adjustments")
            member = _member(row, reasons) | dict(hits=count)
            if parts:
                from .auction import smooth_score
                raw = count * 20 + float(change * 100) + sum(parts.values())
                member.update(raw_score=str(raw), **parts)
                smoothed = smooth_score(str(raw), row["entity_id"], at, priors.get(row["entity_id"]))
                display = "无共享前态凭据，不报平滑分"
                if smoothed:
                    member["smoothed_score"] = smoothed["score"]
                    display = f"平滑分 {smoothed['score']}"
                member["reasons"].append(
                    f"量化原始分 {raw:.2f}，成交分布 {parts['profile']:+}，量能 {parts['volume']:+}，{display}")
            hits.append((count, change, member))
    hits.sort(key=lambda item: (-item[0], -item[1]))
    return [m for _, _, m in hits], gaps


def _fourteen(rows, *, prescreened=False):
    matches, gaps = [], 0
    for row, facts in _decisions(rows, "十四条件", 14):
        if not facts:
            gaps += 1
            continue
        if facts[0].get("pool_exclusion"):
            continue
        eligible = facts[10]["hit"]
        known = sum(f["hit"] is not None for f in facts)
        names = [f["name"] for f in facts if f["hit"] is True]
        count = len(names)
        if eligible is False or eligible is True and count + 14 - known < 6:
            continue
        # Outside the original four-pool scope, the 40 亿 float-cap floor
        # still needs evidence. A known miss of the 50–100 亿 rule is fine.
        if eligible is None or count < 6 or (not prescreened and facts[0]["hit"] is None):
            gaps += 1
            continue
        rate = (200 * count + known) // (2 * known)
        item = _member(row, [f"满足 {count} 项，可判定 {known} 项，命中率 {rate}%", *names])
        matches.append((count, rate, item | dict(hits=count, known=known, rate=rate)))
    matches.sort(key=lambda item: (-item[0], -item[1], item[2]["entity_id"][-6:]))
    return [m for _, _, m in matches[:12]], gaps


def _trend(rows, name, roster=None):
    """V6_BO server.js 3590–91, 6130–31, 6185–98. Never rank by signal score."""
    hits, gaps = [], 0
    if roster is not None:
        index = {row["entity_id"]: row for row in rows}
        rows = [index[key] for key in roster]
    for row in rows:
        matches = [p for p in row.get("patterns", []) if p["group"] == "趋势" and p["name"] == name]
        if len(matches) != 1 or matches[0]["hit"] is None:
            gaps += 1
        elif matches[0]["hit"] is True:
            fact = matches[0]
            member = _member(row, fact["reasons"])
            turnover = Fraction(fact.get("two_day_turnover", "0"))
            if name == "趋势轨道":
                key = (-fact["trend_score"], -fact["flow_rank"], -turnover)
                member.update(trend_score=fact["trend_score"], channel=fact["channel"])
            elif name == "小阳线":
                cap = Decimal(fact["cap_yi"])
                band = sum(cap > upper for upper in (300, 800, 2000))
                key = (band, -fact["run_length"], cap, -turnover)
            else:
                key = (-fact["run_length"], -Decimal(fact.get("zt_pct", "0")), row["entity_id"][-6:])
            hits.append((key, member))
    hits.sort(key=lambda item: item[0])
    limit = {"小阳线": 15, "稳态上行": 12}.get(name)
    return [m for _, m in hits[:limit]], gaps


def _session_members(rows, session, name, cutoff, past):
    source = {r["entity_id"]: r for r in session["rows"]}
    if len(source) != len(session["rows"]):
        raise ValueError("盘中证据重复")
    hits, gaps = [], 0
    for row in rows:
        item = source.get(row["entity_id"])
        if item is None:
            gaps += 1
            continue
        if (item["name"] != row["name"] or item["sector"] != row["sector"]
                or Decimal(item["prior"]) != Decimal(row["prior"])):
            raise ValueError("盘中名册或参考前收与日线冲突")
        if name == "涨停图谱":
            relay = item.get("relay") or {}
            if item.get("kind") != "close" or not item.get("price"):
                gaps += 1
            elif Decimal(item["price"]) != Decimal(row["price"]):
                raise ValueError("盘中收盘与已核日线价格冲突")
            elif relay.get("confirmed_close") is True:
                if conflict := item.get("_streak_conflict"):
                    gaps += 1
                    level = "板次待核，" + conflict
                else:
                    level = f"{relay['streak']} 连板"
                hits.append(_member(row, [f"收盘封板，{level}，开板 {relay['breaks']} 次"]))
            elif relay.get("sealed") is not False:
                gaps += 1
            continue
        focused = name == "重点跟踪"
        kinds = ("focus_in", "focus_out") if focused else ("move",)
        events = [e for e in item["events"] if e["kind"] in kinds]
        # A session may predate the closing batch. Never prolong a trigger or
        # revive an earlier focus_in after a later exit or expired re-entry.
        valid = [e["active"] is True and bool(e.get("valid_until")) and cutoff < parse_timestamp(e["valid_until"])
                 for e in events]
        reasons = (focus_reasons(events, cutoff) if focused else
                   [f"{e['source_time']} {e['reason']}（{'有效' if ok else '已失效'}）"
                    for e, ok in zip(events, valid)])
        if (focused and item["focus"]) or (not focused and events):
            member = _member(row, reasons or ["本批已核关注名单"])
            current = (bool(valid) and valid[-1] and events[-1]["kind"] == "focus_in") if focused else any(valid)
            member["active"] = (current and row["status"] == "eligible" and item.get("status") == "观察"
                                and bool(item.get("valid_until")) and cutoff < parse_timestamp(item["valid_until"]))
            hits.append(member)
        elif focused and events:
            past.append(_member(row, reasons))
        elif not focused:
            # A quote alone cannot establish a complete no-event history.
            gaps += 1
    return hits, gaps


def _pool_holds(rows, session, stops, holds):
    """Use decision-time risk only, including a veto without a matching quote."""
    if not (session or stops or holds):
        return {}
    readings = {r["entity_id"]: r for r in session["rows"]} if session else {}
    guarded = {}
    for row in rows:
        key = row["entity_id"]
        seen = readings.get(key, {})
        hold = holds.get(row["signal_id"]) if holds is not None else seen.get("event_hold")
        reasons = []
        if seen.get("risk_stop"):
            reasons.extend(seen["risk_stop"]["reasons"])
        elif stops and key in stops:
            reasons.append("既有硬风险缺后续实报与更新依据")
        if seen.get("status") in ("暂停", "风险拦截"):
            reasons.append("盘中" + seen["status"])
        if hold == "block":
            reasons.append("关联事件风险未解除")
        if reasons:
            guarded[row["signal_id"]] = "blocked", reasons
        elif hold:
            guarded[row["signal_id"]] = "observe", ["关联事件待复核"]
    return guarded


def _guard_members(pool, guarded, manual):
    """Keep original ranks and historical facts. Never refill a vacated slot."""
    if not guarded:
        return

    def checked(item):
        verdict = guarded.get(item["signal_id"])
        if not verdict or item["status"] == "blocked":
            return item
        status, reasons = verdict
        if status == "observe" and item["status"] != "eligible":
            status = item["status"]
        # Members can be shared between views, e.g. relay and its level-two subset.
        return dict(item, active=False, status=status,
                    reasons=list(dict.fromkeys([*item["reasons"], *reasons])))

    for key in ("inactive", "session_focus"):
        if key in pool:
            pool[key] = [checked(item) for item in pool[key]]
    kept = []
    for item in pool["members"]:
        current = checked(item)
        if current is not item and current["status"] == "blocked" and "inactive" in pool and not manual:
            pool["inactive"].append(current)
        else:
            kept.append(current)
    pool["members"] = kept
    for fact in pool.get("screen", ()):
        verdict = guarded.get(fact["signal_id"])
        if fact["hit"] and verdict and verdict[0] == "blocked":
            fact["hit"] = False
            fact["reasons"].extend([*verdict[1], "风险否决，不递补"])
    if pool["name"] in ("一进二", "二进三", "连板接力") and pool.get("inactive"):
        pool["inactive"].sort(key=lambda m: m.get("rank", 0))


def project_pools(run, *, session=None, relay_reviews=(), market=None, previous_day=None,
                  frontier=None, histories=None, wash=None, prepared_relay=None, quant_priors=None,
                  stops=None, holds=None, with_guards=False):
    """Do not recompute a rule during filtering or promote a candidate to a signal."""
    rows = run["rows"]
    if len({r["entity_id"] for r in rows}) != len(rows) or len({r["signal_id"] for r in rows}) != len(rows):
        raise ValueError("同一批次重复证券或信号")
    scan = None
    if market and "raw_scan" in market.get("system_picks", {}).get("payload", {}):
        from .system_picks import compute_scan
        scan = compute_scan(run, market["system_picks"], histories or {}, frontier=frontier)
    values = {}
    matches, gaps = _quant(rows, quant_priors or {}, run.get("as_of"))
    values["量化发现"] = matches[:50], gaps
    values["全部命中"] = matches, gaps
    # A standalone per-stock assessment has no scan scope. Once a raw scan
    # is supplied, its missing gates cannot widen that scope to every row.
    if scan is None:
        values["十四条件"] = _fourteen(rows)
    values["稳态上行"] = _trend(rows, "稳态上行")
    past = []
    if session is not None:
        cutoff = parse_timestamp(run["as_of"])
        if (any(session[k] != run[k] for k in ("mode", "trade_date", "batch_id"))
                or parse_timestamp(session["as_of"]) > cutoff):
            raise ValueError("盘中池与日线的用途、交易日、批次或截止时间不符")
        for name in ("异动轨迹", "重点跟踪", "涨停图谱"):
            values[name] = _session_members(rows, session, name, cutoff, past)

    if market and "relay" in market:
        if relay_reviews:
            raise ValueError("同批不能混用已发布接力归档与原始重算")
        from .relay import relay_scan
        archives, annotations = relay_scan(
            run, market["relay"], session=session, member=_member, histories=histories or {},
            frontier=frontier, model_receipt=market.get("frontier"), prepared=prepared_relay)
    else:
        archives, annotations = relay_projections(run, session, relay_reviews, _member, histories=histories)
    values.update(archives)
    roster = scan.get("prescreen") if scan is not None else None
    for name in ("趋势轨道", "小阳线"):
        if scan is not None and roster is None:
            values[name] = [], len(rows)
            annotations[name] = dict(reason="缺同批完整初筛名单，不能直接按逐股结果入池")
        else:
            values[name] = _trend(rows, name, roster)
    if scan is not None:
        # market.js:986 uses dashboard-view.js:422, not the owner's watch list.
        # Keep manual focus visible separately in the same session.
        from .pool_receipt import missing, projection
        if "published" in scan:
            by_key = {r["entity_id"]: r for r in rows}
            focused = [(by_key[item["entity_id"]], ["原始扫描聚焦，近五日未出现急涨", *item["paths"]])
                       for item in scan["published"] if item["focused"]]
            found, notes = projection("重点跟踪", focused, _member, "按同批候选原顺序筛选聚焦股，个人关注另见盘中")
        else:
            found, notes = missing("重点跟踪", run, scan["missing"])
        # Manual entries and exits survive the ranked projection. They cannot
        # add a member to it or make an incomplete scan appear complete.
        history = [dict(m, active=False) for m in values.get("重点跟踪", ([],))[0]] + past
        if history:
            notes["重点跟踪"]["session_focus"] = history
        values.update(found)
        annotations.update(notes)
    elif past:
        annotations["重点跟踪"] = dict(inactive=past)
    if wash:
        values.update(wash[0])
        annotations.update(wash[1])
    if market:
        from .shortline import shortline_projection
        from .preseal import preseal_projection
        from .catchup import catchup_projection
        from .system_picks import system_picks_projection
        from .reserve import reserve_projection
        from .auction import auction_projection
        from .momentum import momentum_projection
        from .pool_receipt import missing
        for field, name, project in (("shortline", "短线信号", shortline_projection),
                                     ("preseal", "封板前哨", preseal_projection),
                                     ("catchup", "补涨链", catchup_projection),
                                     ("system_picks", "系统精选", system_picks_projection),
                                     ("reserve", "蓄势池", reserve_projection),
                                     ("auction", "竞价共振", auction_projection),
                                     ("momentum", "盘中动量", momentum_projection)):
            if field not in market:
                continue
            options = {"previous_day": previous_day} if field == "shortline" else {}
            if field in ("system_picks", "shortline"):
                options["scan"] = scan
            if field == "preseal":
                options.update(histories=histories or {}, session=session, auction=market.get("auction"))
            if field in ("auction", "momentum"):
                options.update(session=session, histories=histories or {})
            if field == "reserve":
                options.update(frontier=frontier, histories=histories or {})
            if field == "system_picks":
                options["shortline"] = market.get("shortline")
            additions, labels = project(run, market[field], member=_member, **options)
            # market_receipt has already reconciled the traded set to the
            # independent denominator. A standalone receipt cannot replace it.
            if not run.get("breadth"):
                additions, labels = missing(name, run, "本批尚未对齐全市场合格覆盖，未出完整名单")
            values.update(additions)
            annotations.update(labels)
    if scan is not None:
        from .fourteen_scope import scope
        ids = None
        if ("published" in scan and "补涨链" in values and not values["补涨链"][1]
                and not values["趋势轨道"][1]):
            ids = scope(run, market["system_picks"], histories or {},
                        annotations["补涨链"]["source_order"],
                        [m["entity_id"] for m in values["趋势轨道"][0]])
        if ids is None:
            values["十四条件"] = [], len(rows)
            annotations["十四条件"] = dict(reason="缺四池同批范围、主力门槛或板块资金，不以逐股通过代替入池")
        else:
            index = {row["entity_id"]: row for row in rows}
            values["十四条件"] = _fourteen([index[key] for key in ids], prescreened=True)
            annotations["十四条件"] = dict(scanned=len(ids), reason="涨停、补涨、大单、趋势依次去重前120，按十四条件取前12")
    guarded = _pool_holds(rows, session, stops, holds)
    pools = []
    for name, reason in _DEPENDENCIES.items():
        members, missing = values.get(name, ([], len(rows)))
        if name not in values:
            state = "not_run"
        elif not rows or missing == len(rows) and not members:
            state = "missing"
        elif missing:
            state = "partial"
        else:
            state = "ready"
        pools.append(dict(name=name, state=state, reason=reason, members=members, missing=missing)
                     | annotations.get(name, {}))
        _guard_members(pools[-1], guarded, name == "重点跟踪" and scan is None)
    return (pools, guarded) if with_guards else pools


def research_pool_requirements():
    """No point-in-time universe, frozen decisions or eligibility in this view."""
    return dict(_DEPENDENCIES)
