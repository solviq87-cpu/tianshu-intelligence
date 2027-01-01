"use strict";
function loadRotation(batch,view){
  const area=document.createElement("section");
  area.className="panel data-panel";
  area.innerHTML='<p class="muted">正在核对历史覆盖与板块成分…</p>';
  view.append(area);
  const r=batch.rows[0], query=new URLSearchParams({signal:r.signal_id,snapshot:r.snapshot_id});
  const request=new AbortController();
  workspaceRequest=request;
  apiFetch("/api/rotation?"+query,{cache:"no-store",signal:request.signal})
    .then(response=>{if(!response.ok)throw Error();return response.json();})
    .then(data=>{
      if(request.signal.aborted||!area.isConnected||batch!==run)return;
      if(data.market.trade_date!==batch.trade_date)throw Error();
      showRotation(area,batch,data);
    }).catch(()=>{if(!request.signal.aborted)area.textContent="板块轮动证据未能读取，请核对批次。";});
}
function showRotation(area,batch,d){
  const m=d.market,missing="待核";
  const val=(x,s="")=>x==null?missing:esc(x)+s;
  const pct=x=>val(x,"%"), pp=x=>val(x," 个百分点");
  const index=new Map(batch.rows.map((r,i)=>[r.entity_id,i]));
  const row=id=>batch.rows[index.get(id)];
  const stock=id=>`<button class="text-link" data-member="${index.get(id)}">${esc(row(id).name)} →</button>`;
  const lead={active:"强势",fading:"退潮"};
  const state=g=>lead[g.leadership]||"未确认";
  const risk={block:"市场风险拦截",unknown:"市场风险待核",clear:"原市场风险审核通过"};
  const facts=[
    ["参照指数",m.trend_name?esc(m.trend_name)+" "+pct(m.trend_pct):missing],
    ["大盘相对小盘",pp(m.large_small_pp)],["全市场上涨占比",pct(m.up_pct)],
    ["宽度变化",pp(m.breadth_change_pp)],["成交量变化",pct(m.volume_change_pct)],
    ["成交额变化",pct(m.amount_change_pct)],["收盘涨停 / 触板未封 / 跌停",[m.sealed,m.opened,m.down_limit].map(x=>val(x)).join(" / ")],
    ["连板高度",val(m.height," 板")],["连板晋级率",pct(m.promotion_pct)],
    ["全市场等权涨跌",pct(m.profit_pct)],
    ["昨涨停股今日平均涨跌",m.previous_sealed_count===0?"昨日无涨停":pct(m.previous_sealed_return_pct)]
  ];
  const groupName={industry:"行业",concept:"概念",market:"市场",stock:"个股"};
  const money=(v,estimated)=>v==null?"净流缺证":(estimated?"估计净流 ":"来源披露净流 ")+esc(moneyShort(v));
  area.innerHTML=`<div class="section-head"><h2>市场环境与梯队</h2><small>逐股 ${m.count} / ${m.size??"分母未知"}</small></div>
    <p class="market-risk ${d.risk.state==="block"?"warning":""}">${risk[d.risk.state]} · ${esc(d.risk.reasons.join("、"))}</p>
    <p>${esc(m.facts.join(" · "))}</p>
    <div class="holding-fields">${facts.map(([label,v])=>`<div><small>${label}</small><strong>${v}</strong></div>`).join("")}</div>
    ${d.cohort_research?.length?`<details class="proof-group"><summary>梯队与溢价研究 · 不计分</summary>
      ${d.cohort_research.map(note=>`<p>${esc(note)}</p>`).join("")}
      <small>仅列有据的观察，未列不代表零风险。按当时封板名单计算，包含次日掉队股。</small></details>`:""}
    <small>按收盘和当日参考前收等权计算，未计交易成本和可成交性。</small>
    ${m.ladder.map(l=>`<p>前日 ${l.level} 板　晋级 ${l.promoted} / ${l.total} · ${pct(l.pct)}</p>`).join("")}
    ${d.attribution.source?`<small>${attribution(d.attribution)} · 原始时点 ${esc(stamp(d.attribution.source_time))}</small>`:""}
    <details class="proof-group"><summary class="section-head">市场历史 · ${d.series.length} 个已核交易记录 ${icon("down")}</summary>
    ${d.series.slice().reverse().map(t=>`<p>${esc(t.trade_date)}　宽度 ${pct(t.up_pct)}　成交额 ${esc(moneyShort(t.amount_cny))}　晋级 ${pct(t.promotion_pct)}</p>`).join("")}</details>
    <div class="section-head rotation-head"><h2>行业与概念轮动</h2><small>相对市场 · 成分变化时暂停跨期比较</small></div>
    ${d.focus.length?`<p>下个交易日重点观察 · ${d.focus.map(stock).join(" ")}<br><small>仅供行情跟踪，不表示策略入选或可交易。</small></p>`:""}
    ${d.sectors.map(g=>`<details class="proof-group rotation-group">
      <summary class="section-head"><b>${groupName[g.kind]} · ${esc(g.name)}${g.leadership?" · "+state(g):""}</b>
      <span>${g.count} / ${g.size??"分母未知"}　相对 ${pp(g.relative_pct)} ${icon("down")}</span></summary>
      <p>${g.effective_at?"成分生效 "+esc(stamp(g.effective_at)):"未确认成分时点"}${g.members_changed?" · 成分变化":""}</p>
      <p>等权 ${pct(g.mean_pct)} · 相对变化 ${pp(g.relative_change_pp)} · 涨停扩散 ${pct(g.diffusion_pct)}</p>
      <p>上涨占比 ${pct(g.breadth_pct)} · 涨幅中位数 ${pct(g.median_pct)} · 前两股占正涨幅 ${pct(g.concentration_pct)}</p>
      <p>成交额 ${esc(moneyShort(g.amount_cny))} · 量变化 ${pct(g.volume_change_pct)} · 额变化 ${pct(g.amount_change_pct)}</p>
      <p>披露净流 ${esc(moneyShort(g.net_cny))} · 较前日变化 ${esc(moneyShort(g.flow_change_cny))}</p>
      <p>收盘实算 · ${state(g)}${g.leading_days?" · 已观察 "+g.leading_days+" 日":""} · ${esc(g.leadership_basis)}</p>
      ${g.observed_roles.map(t=>`<p>${stock(t.entity_id)}　${esc(t.role)} · ${esc(t.basis)}
        <br><small>收盘 ${price(row(t.entity_id).price)} · ${pct(row(t.entity_id).pct)} · 组内涨幅名次 ${val(t.return_rank)}
        · 成交额 ${esc(moneyShort(row(t.entity_id).amount))} · ${money(t.net_cny,false)}</small></p>`).join("")}
      ${g.mainline?`<p>来源标注 · ${lead[g.mainline.state]} · ${esc(g.mainline.basis)}</p>`:""}
      ${g.reported_roles.map(t=>`<p>来源标注 · ${stock(t.entity_id)}　${esc(t.role||"角色待核")} · ${esc(t.basis)}</p>`).join("")}
      ${g.mainline_conflict||g.conflicts.length?'<p class="warning">来源标注与收盘实算冲突，相关证券暂停提级。</p>':""}
      <div class="sector-members">${g.members.map(stock).join("")}</div>
      ${g.track.slice().reverse().map(p=>`<small class="track-point">${esc(p.trade_date)}　${state(p)} · 相对 ${pp(p.relative_pct)} · 封板 ${val(p.sealed," 只")} · 净流 ${esc(moneyShort(p.net_cny))}</small>`).join("")}
    </details>`).join("")}
    <div class="section-head rotation-head"><h2>资金和 ETF</h2><small>成交额与资金净流分列</small></div>
    ${d.flows.map(f=>`<p class="check">${groupName[f.scope]} · ${f.scope==="stock"?stock(f.name):f.scope==="market"?"全市场":esc(f.name)}
     　${f.conflict?"净流超过同口径成交额，已隔离":money(f.net_cny,f.estimated)} · ${esc(f.basis)}</p>`).join("")}
    ${d.etfs.map(f=>`<p class="check">${esc(f.name)} ${esc(f.code)}　成交额 ${esc(moneyShort(f.amount_cny))} · ${money(f.net_cny,f.estimated)} · ${esc(f.basis)}</p>`).join("")}
    ${!d.etfs.length&&!d.flows.length?'<p class="muted">本批没有可用资金或 ETF 原件。</p>':""}`;
  area.onclick=e=>{
    const b=e.target.closest("[data-member]");
    if(b&&batch===run)openStock(batch,batch.rows[Number(b.dataset.member)],3);
  };
}
function chartSupplement(series){
  const book=series.book;
  const levels=book?`<details class="proof-group"><summary class="section-head">五档原价 · ${esc(clock(book.source_time))} ${icon("down")}</summary>
    <div class="book-grid"><b>买盘</b><b>价 / 元</b><b>量 / 股</b><b>卖盘</b><b>价 / 元</b><b>量 / 股</b>
    ${book.bids.map((bid,i)=>`<span>买${i+1}</span><span>${price(bid.price)}</span><span>${bid.volume}</span>
    <span>卖${i+1}</span><span>${price(book.asks[i].price)}</span><span>${book.asks[i].volume}</span>`).join("")}</div>
    <small>${esc(book.source)} · 接收 ${esc(stamp(book.received_time))} · 冻结快照，不表示可成交</small></details>`:
    '<p class="muted">无已核五档快照。</p>';
  const actions={none:"无权益变动",split:"拆分",dividend:"派息",rights:"配股",combined:"组合权益"};
  return levels+`<details class="proof-group"><summary class="section-head">原判与公告 ${icon("down")}</summary>
    ${series.markers.slice().reverse().map(m=>`<p class="check">${esc(stamp(m.time))} · ${esc(m.title)}</p>`).join("")}</details>`+
    (series.adjustments.length?`<details class="proof-group"><summary class="section-head">权益与复权依据 ${icon("down")}</summary>
    ${series.adjustments.slice().reverse().map(a=>`<p class="check">${esc(a.trade_date)} · ${actions[a.action]} · 累计因子 ${esc(a.factor)}
      <br><small>基准 ${esc(a.base_date)} · ${attribution(a)}</small></p>`).join("")}</details>`:"");
}
