"""File-only workstation projection of a single research batch."""
from html import escape
from json import dumps


def e(value):
    return escape(str(value if value is not None else "缺失"))


def chart(row):
    values = row["closes"]
    valid = [float(v) for v in values if v != "None"]
    if not valid:
        return "无价格"
    low, high = min(valid), max(valid)
    parts = []
    command = "M"
    for i, value in enumerate(values):
        if value == "None":
            command = "M"
            continue
        parts.append(f"{command}{i*500/max(1,len(values)-1):.1f} {86-80*(float(value)-low)/(high-low or 1):.1f}")
        command = "L"
    return f'<svg viewBox="0 0 500 94" role="img" aria-label="未复权收盘走势"><path d="{" ".join(parts)}" stroke="#057968" fill="none" stroke-width="2"/></svg>'


def render(batch):
    rows = sorted(batch["rows"], key=lambda r:r["state"]!="命中")
    page = ["""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>天枢智策 · 历史研究工作台</title>
<style>
body{margin:auto;max-width:1060px;background:#f1f5f6;color:#193548;font:16px/1.65 system-ui;padding:3%}
header,article,section{padding:22px;border-radius:16px;margin:16px 0;background:white}
header{background:#12344a;color:white}h1,h2,p{margin:6px 0}small{opacity:.85}
a,b{color:#066c5d}a{text-decoration:none}nav{display:flex;gap:24px;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,410px),1fr));gap:16px}
article{margin:0;min-width:0}summary{cursor:pointer;font-weight:600;padding:9px 0}
article:target{outline:3px solid #1e9983}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
td,th{text-align:left;border-bottom:1px solid #deeaeb;padding:8px 3px;font-size:14px}
.warn{background:#fff3da;padding:12px;color:#774900;border-radius:8px}svg{width:100%}
pre{white-space:pre-wrap;overflow-wrap:anywhere}details p{font-size:14px}span{display:inline-block;margin-right:12px}
@media(max-width:550px){section,article,header{padding:12px}td,th{font-size:12px}h1{font-size:23px}}
</style><header id="top">天枢智策　/　历史研究工作台""",
            f'<h1>{e(batch["day"])} · {len(rows)} 只中有 {sum(r["state"]=="命中" for r in rows)} 只命中形态</h1>',
            f'当前重算 {e(batch["created"])}<br>批次 {e(batch["batch"])} · 同花顺扶摇未复权日线 · 通达信末日对照</header>',
            '<nav><a href="#list">选股</a><a href="#risk">风险</a><a href="#cards">个股与复盘</a><a href="#source">原件与时点</a></nav>',
            '<section id="list"><h2>形态筛选</h2>按已收到的日线顺序，五项原形态任一成立即列出。仅限本批，点击证券查看依据。'
            '<table><tr><th>证券</th><th>收盘 / 元</th><th>距20根高点</th><th>研究结果</th></tr>']
    cards = []
    for r in rows:
        x, m = r["last"], r["metrics"]
        code = e(r["entity"][-6:]+"."+r["entity"][:2])
        title = code+" "+e(r.get("name",""))
        hits = e("、".join(r["hits"]) or r["state"])
        label = hits if r["state"]=="命中" else e(r["state"])
        drop = e(m.get("近20根高点回撤%"))
        page.append(f'<tr><td><a href="#s{code}">{title}</a></td><td>{e(x["close_cny_unadjusted"])}</td><td>{drop}%</td><td>{label}</td></tr>')
        cards.append(f'<article id="s{code}"><h2>{title}</h2><b>{hits}</b><p>{e(r["start"])} 至 {e(x["trade_date"])} · {r["count"]} 根</p>'+chart(r))
        cards.append("".join(f'<span>{name} {e(m.get(name))}</span>' for name in ("MA5","MA10","MA20","MA60")))
        cards.append('<p>开 / 高 / 低 / 收（元）　'+' / '.join(e(x[k]) for k in ("open_cny","high_cny","low_cny","close_cny_unadjusted"))+'</p>')
        cards.append(f'<p>扶摇报量 {e(x["volume_shares"])} 股，金额 {e(x["amount_cny"])} 元<br>实收 {e(x["received_time"])}</p>')
        cards.append(f'<div class="warn">距近20根最高价 {drop}% 。{e("、".join(r["risks"]))} {e(r["comparison"])}。正式风险待核。</div>')
        for rule in r["rules"]:
            status = {True:"命中",False:"未达",None:"缺证"}[rule["hit"]]
            cards.append(f'<details {"open" if rule["hit"] else ""}><summary>{status} · {e(rule["name"])}</summary><p>{e("；".join(rule["reasons"]))}</p></details>')
        cards.append('<details><summary>同批复盘 · 此前最多十个观测日</summary>点击形态查看当日依据。每行仅使用截至该日的日线。后一根收盘变化仅作对照，未处理除权、成本与可成交性。末日后续待补。<table><tr><th>日期</th><th>形态</th><th>后一根</th><th>变化%</th></tr>')
        for v in r["review"]:
            names = "、".join(v["hits"]) or ("未命中" if v["known"]==5 else "缺证")
            why = "".join("<p>"+e(t["name"])+" · "+e("，".join(t["reasons"]))+"</p>" for t in v["rules"])
            cards.append(f'<tr><td>{e(v["day"])}</td><td><details><summary>{e(names)}</summary>{why}</details></td><td>{e(v["next_day"])}</td><td>{e(v["change"])}</td></tr>')
        cards.append('</table></details><a href="#top">返回选股 ↑</a></article>')
    page.append('</table></section><section id="risk"><h2>风险与适用范围</h2>当前时点历史研究，无法还原当日原判。无实时推荐、正式评分或通知。按原始未复权序列计算，交易日连续性与权益变动未独立核验。<p>缺适用前收、独立点时名册与核价、最终发布时刻、盘后量额分项、换手、市值、资金及市场、板块和公告风险覆盖。通达信简称仅供识别，量额仅作数值对照。缺证不视为安全。</p></section><div id="cards" class="grid">')
    page.extend(cards)
    page.append('</div><section id="source"><details><summary>原件摘要与实际取得时间</summary>received 为原件实收时刻，null 表示未知。<pre>'+e(dumps(batch["sources"],ensure_ascii=False,indent=2))+'</pre></details></section></html>')
    return "".join(page)
