"""Compact historical predicates, never formal pool membership."""
from collections import Counter


def predicates(row):
    for name in ("rules", "plays"):
        label = "规则" if name == "rules" else "战法"
        for item in row["study"][name]:
            yield label + " · " + item["name"], item["hit"]
    for pool, items in row["pool_checks"].items():
        for item in items:
            yield pool + " · " + item["name"], item["hit"]
    for item in row["rules"]:
        yield "形态 · " + item["name"], item["hit"]


def summarize(row):
    counts = {}
    hits = []
    for name, hit in predicates(row):
        c = counts.setdefault(name, Counter())
        if hit is not None:
            c["known"] += 1
        if hit:
            hits.append(name)
            c["hits"] += 1
    for review in row["review"]:
        change = review["change"]
        for name, hit in predicates(review):
            c = counts.setdefault(name, Counter())
            if hit is not None:
                c["past"] += 1
            if hit:
                c["missing" if change is None else "up" if change > 0 else "down" if change < 0 else "flat"] += 1
    return hits, counts


def merge(report, code, result):
    hits, counts = result
    report["rows"][code] = hits
    for name, stats in counts.items():
        report["counts"].setdefault(name, Counter()).update(stats)


def attach(market, research, entry, windows):
    from .history_market import pinned
    from .facts import _check
    result = pinned(entry)
    expected = set(windows) | {r["entity"][-6:]+"."+r["entity"][:2] for r in research["rows"]}
    index = next(i for i in market["indexes"] if i["code"] == "000001.SH")
    _check(result["day"] == market["day"] == research["day"]
           and result["batch"] == research["batch"] and result["rows"].keys() == expected
           and result.get("short_digest") == market["local_history"].get("short_digest")
           and result["manifest"] == market["local_history"]["digest"]
           and result["index"] == index["digest"] and result["pages"] == market["field_evidence"]["pages"],
           "复算范围不一致")
    totals = Counter()
    for hits in result["rows"].values():
        _check(isinstance(hits, list) and len(set(hits)) == len(hits)
               and set(hits) <= result["counts"].keys(), "命中项不符")
        totals.update(hits)
    for name, stats in result["counts"].items():
        _check(totals[name] == stats.get("hits", 0) <= stats.get("known", 0) <= len(expected)
               and sum(stats.get(k, 0) for k in ("up","flat","down","missing")) <= stats.get("past", 0)
               <= result["reviews"], "分项计数不符")
    for row in market["rows"]:
        if row["code"] in expected:
            row["observed"] = result["rows"][row["code"]]
    market["scan"] = dict(count=len(expected), stats=result["counts"], reviews=result["reviews"],
                          created=result["created"], digest=entry[1])


def build(path, target):
    """Explicit offline build. No collection or archive mutations."""
    from datetime import datetime
    from hashlib import sha256
    import json
    from pathlib import Path
    from .collection_state import decode, private_read
    from .owner import _private_file
    from .history_market import snapshot
    from .history_research import projection
    from .history_local import enrich, detail
    from tools.verify_daily import CHINA
    spec = decode(private_read(path))["market_receipts"]
    market = snapshot(spec)
    windows = {}
    enrich(market, spec, windows)
    study = projection(path, market=market)
    data = dict(day=market["day"], manifest=spec["local_days"][1], index=spec["indexes"][1][1],
                short_digest=market["local_history"].get("short_digest"),
                batch=study["batch"], pages=market["field_evidence"]["pages"], rows={}, counts={}, reviews=0)
    def include(code, row):
        if code in data["rows"] or row["last"]["trade_date"] != data["day"]:
            raise ValueError("复算日期不符或重复证券")
        merge(data, code, summarize(row))
        data["reviews"] += len(row["review"])
    for row in study["rows"]:
        include(row["entity"][-6:]+"."+row["entity"][:2], row)
    for code, window in windows.items():
        include(code, detail(window, market, study)["rows"][0])
    data["created"] = datetime.now(CHINA).isoformat()
    raw = json.dumps(data, ensure_ascii=False).encode()
    with _private_file(Path(target), raw):
        pass
    return sha256(raw).hexdigest()


def attach_legacy_conditions(market, research, windows):
    """Index the very same historical clauses shown on the detail page, never pool hits."""
    from .collection_state import _RECORD
    from .history_technical import archived_components
    index = {}
    for entry in research.get("rows", []):
        code = entry["entity"][-6:]+"."+entry["entity"][:2]
        if code in index or code in windows:
            raise ValueError("历史分项重复证券")
        index[code] = entry
    stats, links = {}, []
    for row in market["rows"]:
        code = row["code"]
        if code in windows:
            raw, original, *_ = windows[code]
            data = list(_RECORD.iter_unpack(raw[-21*_RECORD.size:]))
            if not data or original["code"] != code or str(data[-1][0]) != market["day"].replace("-", ""):
                continue
            points = [dict(open=o, high=h, low=low, close=c, volume=vol)
                      for _, o, h, low, c, _, vol, _ in data]
            # All indexed clauses are invariant to common price scaling (fen vs yuan).
            # Fraction inputs avoid intermediate float rounding. Detail notes use yuan.
            extra = original.get("extra")
        elif code in index:
            points = index[code]["points"][-21:]
            if not points or points[-1]["time"] != market["day"]:
                continue
            extra = index[code].get("extra")
        else:
            continue
        matched = []
        for fact in archived_components(points, (extra or {}).get("turnover_pct")):
            key = fact["key"]
            if ":" not in key or type(fact["result"]) is not bool:
                continue
            name = ("箱体震荡 · " if key.startswith("28:") else "")+fact["name"]
            item = stats.setdefault(key, dict(name=name, known=0, hits=0))
            item["known"] += 1
            if fact["result"]:
                item["hits"] += 1
                matched.append(key)
        links.append((row, matched))
    for row, matched in links:
        row["legacy_checks"] = matched
    market["legacy_conditions"] = stats
