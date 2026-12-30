"""Dated changes to focus, and the closing move from V6_BO/server.js:15308–15428."""
from decimal import Decimal, ROUND_HALF_UP

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .pool_receipt import _member


def focus_timeline(events, cutoff):
    """Events are already in source order. Keep expiry separate from supersession."""
    changes = [e for e in events if e["kind"] in ("focus_in", "focus_out")]
    if not changes:
        return
    last = parse_timestamp(changes[-1]["source_time"])
    for e in changes:
        at = parse_timestamp(e["source_time"])
        if at > cutoff or e.get("received_time") and parse_timestamp(e["received_time"]) > cutoff:
            raise ValueError("重点变更晚于核对时点")
        if at < last:
            state = "已被后续变更取代"
        elif e["kind"] == "focus_out":
            state = "已退出"
        elif not e["active"] or not e.get("valid_until") or cutoff >= parse_timestamp(e["valid_until"]):
            state = "已失效"
        else:
            state = "跟踪中"
        yield e, state


def focus_reasons(events, cutoff):
    reasons = []
    for e, state in focus_timeline(events, cutoff):
        when = parse_timestamp(e["source_time"]).astimezone(CHINA).time().isoformat()
        action = "加入重点" if e["kind"] == "focus_in" else "退出重点"
        reasons.append(f"{when} {action} · {e['reason']}（{state}）")
    return reasons


def closing_move(row, window, cap, evidence):
    """Use only the contiguous, reference-linked suffix from prior_bars."""
    name = row["name"].upper()
    if (name.startswith(("S", "*ST")) or "退" in name or evidence.get("is_st") is True
            or evidence.get("tradable") is False or cap is not None and Decimal(cap) < 4_000_000_000):
        return False
    bars = window[-4:]
    if (len(bars) < 4 or cap is None or evidence.get("is_st") is not False
            or evidence.get("tradable") is not True
            or any(x.get("action", "none") != "none" for x in bars[1:])
            or any(not x.get("volume") for x in bars)):
        return None
    # Match the original binary64 comparison BEFORE rounding for display.
    start, end = (float(bars[i]["close"]) for i in (0, -1))
    code = row["entity_id"][-6:]
    limit = 30 if code.startswith(("30", "68")) else 40 if code.startswith(("8", "4", "92")) else 20
    gain = (end - start) / start * 100
    if gain < limit * .8:
        return False
    pct = Decimal.from_float(gain).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return dict(gain_pct=str(pct), threshold=limit, stage="top" if gain >= limit else "near",
                start_date=bars[0]["trade_date"], end_date=bars[-1]["trade_date"])


def merge_movements(run, pools, results):
    """Preserve independently observed events, without reclassifying them as rule hits."""
    pool = next(p for p in pools if p["name"] == "异动轨迹")
    events = {m["entity_id"]: m for m in pool["members"]}
    hits = []
    for row in run["rows"]:
        key = row["entity_id"]
        move = results[key]
        if not move:
            continue
        status = "达到" if move["stage"] == "top" else "接近"
        reason = f'{move["start_date"]} 起三交易日涨幅 {move["gain_pct"]}%，{status} {move["threshold"]}% 阈值'
        item = events.pop(key, None) or _member(row, [])
        item["reasons"].insert(0, reason)
        item.update(movement=move, formal=False)
        hits.append(item)
    hits.sort(key=lambda m: Decimal(m["movement"]["gain_pct"]), reverse=True)
    gaps = sum(x is None for x in results.values())
    members = hits + list(events.values())
    pool.update(members=members, missing=gaps, state="ready" if not gaps else
                "partial" if members or gaps < len(results) else "missing",
                reason="连续四收盘核三交易日涨幅，按涨幅降序，同分并列。另列盘中事件，缺市值、连续行情或遇权益断点不推算。")
