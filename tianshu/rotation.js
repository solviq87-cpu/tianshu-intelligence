"use strict";
function moodPct(n){
  return n==null||!Number.isFinite(Number(n))?"缺证":Number(n).toFixed(2)+"%";
}
function discipline(level,phase,blocked){
  if(blocked)return "市场风险拦截，优先控制风险";
  if(phase==="退潮")return "退潮，优先控制风险";
  if(level==="过热")return (phase==="修复"?"修复待确认，":"")+"防追高，评估减仓";
  if(level==="冰点"||level==="过冷")return "防守为主，谨慎开仓";
  if(phase==="修复")return "修复期观察确认";
  if(phase==="分歧")return "分歧期等待确认";
  if(level==="温和")return "维持正常纪律";
  if(level==="活跃")return "结合独立风险结论再评估加仓";
  return "证据不足，观察确认，先核风险";
}
function historyMood(m){
  const a=m.mood, t=a?.trend?.at(-1), v=a?.latest, p=moodPct;
  if(!t||!v||a.day!==m.day)return '<div><b>大盘情绪 · 待核</b><br>缺同日可比样本，先核风险</div><div><b>赚钱效应 · 待核</b><br>缺历史分布</div>';
  return `<div><b>大盘情绪 · 部分研判</b><br>全市场温度待核 · 短线接力缺证
    <br>样本温度 ${esc(a.level||"指标未一致")} · 方向 ${esc(a.phase||"未确认")}
    <br><strong>${esc(a.level==="活跃"?"活跃样本，风险未核，等待确认":discipline(a.level,a.phase,false))}</strong>
    <br><small>历史纪律提示，不能单独决定买卖</small><div id="mood-live"></div>
    <details><summary>依据与趋势 · ${esc(a.day)}</summary>
    <p>通达信与扶摇未复权日线。末日名册中 ${t.count} 只连续 42 日可比。收涨占比、中位数和下十分位各与此前 20 日比较，按五等分从冰点、过冷、温和、活跃到过热，同档才标温度。并列取中秩。</p>
    <p>三项同跌为退潮，同升且前日均低于参考中位数为修复，其他同升为升温，涨跌并存为分歧。仅看样本，未做样本外验证。</p>
    <p>全市场缺点时名册及适用前收。主板、创业板、科创板、北交所须按逐股当日有效限价与例外核实。涨跌停、炸板率、连板梯队、晋级率、昨涨停及昨连板溢价均缺证。</p>
    <p>通达信本机读取 ${a.read_at?esc(stamp(a.read_at)):"待核"}，原始实收待核。</p>
    ${a.trend.slice().reverse().map(x=>`<p>${esc(x.day)} · 收涨 ${p(x.breadth)} · 中位 ${p(x.middle)} · 下十分位 ${p(x.tail)} · 股数变化 ${p(x.volume)}</p>`).join("")}</details></div>
    <div><b>赚钱效应 · 相邻两日 ${v.count} 只</b><br>涨 ${v.up}　平 ${v.flat}　跌 ${v.down}
    <br>收涨 ${p(v.breadth)} · 中位 ${p(v.middle)}<br>下十分位 ${p(v.tail)} · 下跌股中位 ${p(v.losses)}
    <details><summary>亏钱效应与量能</summary>
    <p>${v.count} 只相邻收盘变化，按股等权。下十分位取升序第 ⌊(样本数−1)/10⌋+1 只。</p>
    <p>连续样本中 ${t.volume_count} 只同股成交股数较前日 ${p(t.volume)}，按来源原报，非资金流向。</p>
    <p>昨日收盘处于近 20 日收盘最高的 ${t.high_count} 只，今收距两日最高价中位 ${p(t.retreat)}。</p>
    <p>连续两个 5 日区间收涨的行业指数 ${t.sectors?t.persistent+" / "+t.sectors:"缺证"}。不推断板块资金。</p></details></div>`;
}
function closeMood(d){
  const m=d.market,x=m.distribution,p=moodPct,[l,f]=d.mood.market,[r,g]=d.mood.relay;
  const risk=d.risk.state;
  return `<div class="brief"><div><b>大盘情绪 · 收盘研究 ${esc(m.trade_date)}</b><div id="mood-live"></div>
    <br>全市场 ${esc(l||"待核")} · ${esc(f||"方向待核")}<br>短线接力 ${esc(r||"待核")} · ${esc(g||"方向待核")}
    <br>${risk==="unknown"?"市场风险待核，观察确认":esc(discipline(l,f==="退潮"||g==="退潮"?"退潮":f,risk==="block"))}
    <small> · 不单凭情绪交易</small></div>
    <div><b>赚钱效应</b><br>中位 ${p(x?.middle)} · 下十分位 ${p(x?.tail)}
    <details><summary>接力与风险依据</summary>涨停 ${m.sealed??"待核"} · 跌停 ${m.down_limit??"待核"} · 触板未封率 ${p(m.broken_pct)}
    <br>晋级 ${p(m.promotion_pct)} · 昨封板 ${p(m.previous_sealed_return_pct)} · 昨连板 ${p(m.chain_pct)} · 昨连板日内回撤中位 ${p(m.chain_drawdown)}
    <br>成交量变化 ${p(m.volume_change_pct)} · 强势延续 ${d.sectors.filter(s=>s.leading_days>1).map(s=>esc(s.name)).join("、")||"待核"}
    <br>前 20 日五等分同档才显示。市场看宽度、中位、下十分位和涨跌停净占比，接力看晋级、昨日两队表现、回撤和封住比例。缺证或不同档不定级。量能和行业单列核对。</details></div></div>`;
}
function loadRotation(batch,view,compact=false){
  const area=document.createElement("section");
  area.className="panel data-panel";
  area.innerHTML='<p class="muted">正在核对历史覆盖与板块成分…</p>';
  view.append(area);
  const r=batch.rows[0], query=new URLSearchParams({signal:r.signal_id,snapshot:r.snapshot_id});
  const request=new AbortController();
  if(!compact)workspaceRequest=request;
  apiFetch("/api/rotation?"+query,{cache:"no-store",signal:request.signal})
    .then(response=>{if(!response.ok)throw Error();return response.json();})
    .then(data=>{
      if(request.signal.aborted||!area.isConnected||batch!==run||exiting)return;
      if(data.market.trade_date!==batch.trade_date)throw Error();
      if(compact){area.innerHTML=closeMood(data);const c=$("receipt-clock");if(c?.health)paintDeskTape(c,$("pulse")?.deskTape);}
      else showRotation(area,batch,data);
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
