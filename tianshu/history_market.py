"""Read pinned TQ pages for observation only. Never promote auction data to full-day bars."""
from collections import Counter
from hashlib import sha256
import json
import re

from .closing_rows import _dated_rows, check_tq_page
from .collection_state import decode, private_read
from .facts import _check
from .history_workspace import components, industries


def snapshot(spec, day, sources):
    raw = private_read(spec["names"])
    config = spec["market_pages"]
    _check(sha256(raw).hexdigest() == config["roster"], "名册摘要不符")
    roster = decode(raw)["result"]
    _check(roster["ErrorId"] == "0", "名册错误")
    names = {}
    for item in roster["Value"]:
        code = item["Code"]
        _check(re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code) and code not in names
               and isinstance(item["Name"], str) and item["Name"].strip(), "名册证券重复或无效")
        names[code] = item["Name"]
    rows = []
    seen = set()
    batches = []
    for path, digest in config["pages"]:
        raw = private_read(path)
        _check(sha256(raw).hexdigest() == digest, "行情原页摘要不符")
        result = decode(raw)["result"]
        values = result["Value"]
        _check(values and values.keys() <= names.keys() and not seen.intersection(values),
               "行情重复或超出名册")
        seen.update(values)
        # Validate the original envelope before isolating individual entries.
        check_tq_page(result)
        accepted = 0
        for code, entry in values.items():
            entity = code[-2:] + ":stock:" + code[:6]
            row = dict(entity=entity, name=names[code], status="字段待核")
            rows.append(row)
            count = result["KlineTotal"][code]
            if entry == {"ErrorId": "0", "Value": []} and count in (0, 1):
                row["status"] = "空记录"
                continue
            single = dict(ErrorId="0", has_more=False, KlinePaged=True, stock_total=1,
                          KlineTotal={code: count}, Value={code: entry})
            try:
                bar = _dated_rows(json.dumps(dict(result=single)).encode(), "tdx-tq-day", day, [entity])[entity]
            except (KeyError, TypeError, ValueError, ArithmeticError):
                if (isinstance(entry, dict) and entry.get("Date") == [day.replace("-", "")]
                        and entry.get("Volume") == ["0.00"] and entry.get("Amount") == ["0.00"]):
                    row["status"] = "零量额待核"
                continue
            shares = bar["auction_shares"]
            amount = bar["auction_wan"] * 10000
            # Allow one display increment for screening only, never infer exact yuan.
            if not (0 < shares < 2**53 and bar["low_cny"] * shares - 100 <= amount
                    <= bar["high_cny"] * shares + 100):
                row["status"] = "量额冲突"
                continue
            row.update(status="有成交", open=bar["open_cny"], high=bar["high_cny"],
                       low=bar["low_cny"], close=bar["close_cny_unadjusted"],
                       shares=shares, amount_display_cny=amount)
            row["intraday_pct"] = round(float((row["close"] / row["open"] - 1) * 100), 3)
            row["drawdown_pct"] = round(float((1 - row["close"] / row["high"]) * 100), 3)
            item = dict(bar, volume_shares=None, amount_cny=None)
            tests = components([item])["十四条件"]
            row["price_check"] = next(t["hit"] for t in tests if t["name"] == "股价")
            accepted += 1
        batches.append(dict(sha256=digest, count=len(values), accepted=accepted))
    for code in names.keys() - seen:
        rows.append(dict(entity=code[-2:]+":stock:"+code[:6], name=names[code], status="缺页"))
    industries(rows, spec.get("industry_pages", []), sources)
    return dict(day=day, source="通达信 TQ", received=None, batches=batches,
                counts=dict(Counter(r["status"] for r in rows)), rows=sorted(rows, key=lambda r: r["entity"]))
