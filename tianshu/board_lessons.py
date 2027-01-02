"""Fixed descriptive contrasts, separate from trading rules and frozen picks."""
from collections import Counter
from decimal import Decimal


def compare(book, quotes, days, names, roles):
    groups = {k:Counter() for k in ("首板次开高于原收", "首板次开未高于原收",
              "首板回踩守低点", "首板回踩守原收", "断板后量价反包", "同题材龙头中军")}
    endings = {}
    skipped = 0

    def follow(label, start, j, offset, bars):
        stats = groups[label]
        end = j + offset + 1
        if j+1 >= len(bars):
            stats["pending"] += 1
            return
        if bars[j+1][1] <= 0:
            stats["missing"] += 1
            return
        delta = bars[j+1][0]-bars[j][0]
        stats["up" if delta>0 else "down" if delta<0 else "flat"] += 1
        if start > endings.get(label, -1):
            stats["windows"] += 1
            endings[label] = end

    def same(row, name, bar):
        return row and row["name"]==name and Decimal(row["price_cny"])==Decimal(str(bar[0]))

    for i, day in enumerate(days):
        for code, item in book.get(day, {}).get("limit-up-pool", {}).get("rows", {}).items():
            offset, bars = quotes.get(code, (0, []))
            j = i-offset
            name = names.get(code, {}).get("name")
            if not (0 <= j < len(bars) and same(item, name, bars[j]) and bars[j][1]>0):
                skipped += 1
                continue
            if any(x["role"] in ("龙头","中军") for x in roles.get(day, {}).get(code, [])):
                follow("同题材龙头中军", i, j, offset, bars)
            if item["streak"] == 1:
                if j+1 < len(bars) and bars[j+1][1]>0:
                    high = bars[j+1][3] > bars[j][0]
                    follow("首板次开高于原收" if high else "首板次开未高于原收", i, j, offset, bars)
                for label, floor in (("首板回踩守低点",bars[j][4]),("首板回踩守原收",bars[j][0])):
                    stats = groups[label]
                    for k in range(j+1,j+4):
                        if k+1 >= len(bars):
                            stats["immature"] += 1
                            break
                        c,v,h,_,low = bars[k]
                        nxt = bars[k+1]
                        if min(v,nxt[1]) <= 0:
                            stats["missing"] += 1
                            break
                        if low < floor or nxt[4] < floor:
                            stats["lost"] += 1
                            break
                        if c < bars[k-1][0] and v < bars[k-1][1]:
                            if nxt[0]>h and nxt[1]>v:
                                follow(label, i, k+1, offset, bars)
                                break
                            stats["failed_attempts"] += 1
            if j>=3 and j+2<len(bars):
                after = book.get(days[i+1], {})
                broken = after.get("limit-break-pool", {}).get("rows", {}).get(code)
                if not same(broken,name,bars[j+1]) or code in after.get("limit-up-pool",{}).get("rows",{}):
                    continue
                c,v,*_ = bars[j+2]
                previous = bars[j-3:j+2]
                if min(x[1] for x in previous)<=0 or v<=0:
                    groups["断板后量价反包"]["missing"] += 1
                elif c > max(bars[j][2],bars[j+1][2]) and v>bars[j+1][1] and v*5>=sum(x[1] for x in previous):
                    follow("断板后量价反包", i, j+2, offset, bars)
                else:
                    groups["断板后量价反包"]["failed_attempts"] += 1
    return dict(groups=groups, skipped=skipped, version="board-comparison-1",
                dates=sum("limit-up-pool" in book.get(day,{}) for day in days))
