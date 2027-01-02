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
  const limits=m.cycle?.series?.at(-1)?.limits;
  return `<div><b>大盘情绪 · 部分研判</b><br>全市场温度待核 · 接力晋级待核${limits?`<br>限价样本 ${limits.valid} 只 · 封板 ${limits.groups["收盘达上限"]??0} · 原报最高 ${limits.high??"待核"} 板`:""}
    <br>样本温度 ${esc(a.level||"指标未一致")} · 方向 ${esc(a.phase||"未确认")}
    <br><strong>${esc(a.level==="活跃"?"活跃样本，风险未核，等待确认":discipline(a.level,a.phase,false))}</strong>
    <br><small>历史纪律提示，不能单独决定买卖</small><div id="mood-live"></div>
    <details><summary>依据与趋势 · ${esc(a.day)}</summary>
    <p>通达信与扶摇未复权日线。末日名册中 ${t.count} 只连续 42 日可比。收涨占比、中位数和下十分位各与此前 20 日比较，按五等分从冰点、过冷、温和、活跃到过热，同档才标温度。并列取中秩。</p>
    <p>三项同跌为退潮，同升且前日均低于参考中位数为修复，其他同升为升温，涨跌并存为分歧。仅看样本，未做样本外验证。</p>
    <p>全市场缺点时名册及适用前收。主板、创业板、科创板、北交所须按逐股当日有效限价与例外核实。收盘限价与连板天数仅按可核日的原报样本观察。炸板率、晋级率和昨日溢价待核。</p>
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
  if(d.cycle?.length){
    const root=document.createElement("div");
    root.className="cycle-view";
    area.querySelector(".holding-fields").after(root);
    cycleBoard(root,{series:d.cycle},false);
  }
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

// Same date cursor for all three panels. Historical observations never fill formal lanes.
function cycleCandles(bars){
  const min=Math.min(...bars.map(b=>b[3])),max=Math.max(...bars.map(b=>b[2]));
  const y=v=>5+90*(max-v)/(max-min||1);
  return `<svg viewBox="0 0 300 102" role="img" aria-label="截至所选日的未复权日K">${bars.map(([day,o,h,l,c],i)=>{
    const x=8+i*15,color=c>o?"#c44339":c<o?"#087765":"#697488";
    return `<g stroke="${color}" fill="${color}"><title>${esc(day)} · 开 ${o} 高 ${h} 低 ${l} 收 ${c}</title>
      <path d="M${x} ${y(h)}V${y(l)}"/><rect x="${x-4}" y="${Math.min(y(o),y(c))}" width="8" height="${Math.max(1,Math.abs(y(o)-y(c)))}"/></g>`;
  }).join("")}</svg>`;
}
function limitNotes(x){
  const r=x.observation;
  return `<p>通达信同日扩展页 ${esc(r.page)} · 上限 ${esc(r.upper)} 元 · 下限 ${esc(r.lower)} 元 · ${esc(r.tags.join("、"))}</p>
    <p>${esc(r.issue||"原报日期与收盘核对通过")} · ${esc(x.status||"交易状态待核")} · ${x.risk?"有风险标记，时点待核":"风险未核清"}</p>
    <p>成交 ${esc(x.amount)} 万元 · 换手 ${x.turnover==null?"待核":esc(x.turnover)+"%"} · 消息原因待核，缺首末封、开板次数与封单证据。</p>`;
}
function boardInfo(l,button){
  if(!l)return "";
  const g=l.groups;
  return `<div class="check"><b>收盘限价观察 · 通达信 ${l.valid} / ${l.total} 只</b>
    <p>按当日逐股上下限和日线核对。收盘达上限 ${g["收盘达上限"]??0} 只，其中 ${l.graded} 只同日名称、最近涨停日期与原报连板天数可对照。样本最高 ${l.high??"待核"} 板。未核全市场高度。</p>
    <div class="periods">${Object.entries(g).map(([k,n])=>button("board/"+k,k,n)).join("")}</div>
    <small>${esc(Object.entries(l.reasons).map(([k,n])=>k+" "+n+" 只").join(" · "))}。未覆盖和零值不作无限价。非一字封板不等于换手充分。</small>
    <details><summary>上限收盘分行业 · 末日归属</summary>${Object.entries(l.industries).map(([k,n])=>`<button data-industry-filter="${esc(k)}">${esc(k)} ${n}</button>`).join(" ")}</details>
    <p>下一交易日观察 · 首板核一进二，二板核二进三。按来源原报分组，缺前一交易日完整限价与合法母榜，不判晋级率。盘前核风险，09:25 核撮合，09:30 后核承接。出现风险或依据失效即停止确认。非正式入选。</p></div>`;
}
function providerPanel(t,button){
  if(!t)return "";
  const entries=Object.entries(t.counts);
  return `<div class="check"><b>扶摇历史专题 · 按当日名单回看</b>
    <div class="periods">${Object.entries(t.groups).filter(([k])=>!k.startsWith("归因 · ")&&!t.plan?.[k]).map(([k,n])=>button("topic/"+k,k,n)).join("")}</div>
    ${t.plan?`<h3>下一交易日 · 分档观察</h3>
      <div class="periods">${Object.entries(t.plan).map(([k,n])=>button("topic/"+k,k,n)).join("")}</div>
      <small>两源同名、同价且板高一致，剔除风险标记、新股及资格待核。按原报档位观察，未通过正式策略筛选。角色可能重叠。09:25 核撮合，09:30 后核量价承接，新增风险或来源冲突即暂停。</small>`:""}
    ${t.themes?.length?`<details class="check"><summary>同题材归因与梯队观察 · ${t.themes.length} 组</summary>
      <p>仅按扶摇涨停原因用加号拆分，同词至少两股才成组。按原连板高度、成交额排前列，前列以外成交额最高者为中军。并列或证据缺失不强判。同股可见多组，不累计资金。</p>
      <small>首日指当前样本内连续出现的起日，信息在本机实收后才可知。归因不等于点时概念成分，换位不证明卡位。补涨须独立净流入与放量依据。</small>
      ${t.themes.map(g=>`<div class="periods">${button("topic/归因 · "+g.name,g.name,g.count)}<span>从 ${esc(g.first)} 连续 ${g.days} 日 ${g.before?" · 上日 "+g.before+" 只":""} · ${g.leader?"样本龙头 "+esc(g.leader):esc(g.gap||"待核")}${g.center?" · 中军 "+esc(g.center):""}${g.changed?" · 前排变化，昨日 "+esc(g.changed):""}</span></div>`).join("")}</details>`:""}
    <p>回封轨迹待核 · 原报开板后收盘涨停、开板未封专题与日线触板分别列示，不合算炸板率。次日高开概率缺逐日适用前收与完整可比样本。</p>
    <p>前日涨停专题 ${t.mother??"待核"} 只 · ${Object.entries(t.excluded||{}).map(([k,n])=>esc(k)+"排除 "+n+" 只").join("，")||"无已知排除"}
    ${Object.entries(t.prior_rejected||{}).map(([k,n])=>" · 母榜"+esc(k)+" "+n+" 条").join("")}</p>
    ${Object.entries(t.rates||{}).map(([n,x])=>`<p>昨 ${esc(n)} 板 → 延续 ${x.promoted} / ${x.total} · ${moodPct(x.pct)} · 未延续 ${x.total-x.promoted} 只</p>`).join("")}
    <small>历史样本延续率要求前日原报名单、同名同股、同日名册与逐股限价、相邻价和快照前收一致。快照未注明日期，非正式晋级率。同源延续只核两天名单，不据消失推断失败。</small>
    <details><summary>专题来源、时点及排除</summary>${entries.map(([k,x])=>`<p>同花顺扶摇 · ${esc(k)} · 采用 ${x.valid} / ${x.total} · 就绪 ${esc(stamp(x.ready))} · 实收 ${esc(stamp(x.received))}（北京）${Object.entries(x.rejected).map(([label,n])=>" · "+esc(label)+" "+n).join("")}</p>`).join("")}
    <p>只用专题明细。汇总、天梯与通达信原报口径独立，分档和总数冲突不混算。专题分钟及开板次数不证明逐笔轨迹，缺记录不作零次。</p></details></div>`;
}
function providerDetail(x){
  const cap=v=>v==null?"待核":(Number(v)/1e8).toFixed(2)+" 亿";
  return `<p>总市值 ${cap(x.cap)} · 流通 ${cap(x.floating)} · 换手 ${x.turnover==null?"待核":esc(x.turnover)+"%"}<br>
    成交 ${x.shares??"待核"} 股 · ${x.amount==null?"金额待核":(Number(x.amount)/10000).toFixed(2)+" 万元"} · 封单／成交额 ${x.ratio==null?"待核":x.ratio+"%"}</p>`+
    x.provider.map(p=>`<p>扶摇 · ${esc(p.label)} · 涨跌 ${moodPct(p.change_pct)} · 实收 ${esc(stamp(p.received))}</p>
    ${p.streak?`<p>原报 ${p.streak} 板 · 涨停时间 ${esc(p.limit_up_minute)} · 原报开板 ${p.reported_opens??"待核"} · 首封、末封与逐笔回封待核 · 封单额 ${esc(p.seal_amount_cny)} 元 · 峰值 ${esc(p.max_seal_amount_cny)} 元</p>
      <p>来源归因 · ${esc(p.vendor_reason||"待核")}。未按公开消息原文独立确认，不能倒填盘中原因。</p>`:
      p.label==="跌停专题"?`<p>原报首次跌停 ${esc(p.first_limit_minute)} · 末次 ${esc(p.last_limit_minute)}</p>`:
      `<p>原报开板次数 ${p.breaks??"待核"} · 首封 ${esc(p.first_seal_time||"待核")} · 末封 ${esc(p.last_seal_time||"待核")}</p>`}`).join("")+
    (x.roles||[]).map(v=>`<p>归因组 · ${esc(v.name)} · 样本${esc(v.role)}${["龙头","龙二"].includes(v.role)?"（前排）":""} · 同组 ${v.count} 只 · ${v.height} 板 · 通达信成交额约 ${(v.amount/10000).toFixed(2)} 万元</p>`).join("")+
    `<p>${x.prior_streak?"此前一日原报 "+x.prior_streak+" 板 · ":""}${x.st||x.risk?"有风险标记，须复核":"风险未核清"} · 行业按末日名册。 ${esc(x.warnings.join("、"))}</p>
    ${x.bars.length?"<small>同码同名同收盘 · 截至所选日 "+x.bars.length+" 根日 K</small>"+cycleCandles(x.bars):"<p>缺同口径 K 线，不拼接</p>"}`;
}
function cycleBoard(root,source,historical){
  const all=source?.series;
  if(!root||!all?.length)return;

  let cursor=all.length-1, span=20, group=historical?(all.at(-1).topics?"topic/涨停专题":"risk"):"1", start=0, query="", request;
  const storeKey="ts-cycle-v1-"+section, orders=["梯队优先","行业","板数","封单占比","开板次数","代码"],
    filters=["全部","龙头","前排","中军","跟风","其他角色","角色待核","曾开板","零次开板","开板待核","风险复核"];
  let order=orders[0],where=filters[0];
  const opts=(arr,v)=>arr.map(t=>`<option ${t===v?"selected":""}>${t}</option>`).join("");
  if(historical)try{
    const p=JSON.parse(sessionStorage.getItem(storeKey));
    const i=all.findIndex(x=>x.day===p?.day);
    if(p&&i>=0&&p.generation===source.generation&&p.until===accessState.expires_at&&orders.includes(p.order)&&filters.includes(p.where)&&
       Number.isInteger(p.start)&&p.start>=0&&p.start<=100000&&p.start%15===0&&typeof p.query==="string"&&p.query.length<=32&&typeof p.group==="string"&&
       (["up","down","flat","risk"].includes(p.group)||/^(board|topic)\//.test(p.group))){
      cursor=i;span=i<all.length-20?all.length:20;({order,where,query,group,start}=p);
    }
  }catch{}
  const fmt=x=>x??"待核", rate=(d,n)=>d.rates?.[n]?.rate;
  function chart(title,values,max){
    const width=values.length;
    return `<div class="cycle-line"><b>${title}</b><div class="cycle-bars">${values.map((v,j)=>{
      const i=all.length-width+j,t=all[i],value=v==null?"待核":Number(v).toFixed(2);
      const bar=v==null?"·":`<svg viewBox="0 0 10 44" preserveAspectRatio="none"><rect x="1" width="8" y="${42-40*v/max}" height="${Math.max(.8,40*v/max)}"/></svg>`;
      return `<button data-point="${i}" aria-label="${esc(t.day)} ${title} ${value}" aria-pressed="${i===cursor}" title="${esc(t.day)} · ${value}">${bar}</button>`;
    }).join("")}</div></div>`;
  }
  function draw(){
    const d=all[cursor], points=all.slice(-span), g=d.groups||{}, a=historical?d.topics?.rates:d.rates;
    if(group.startsWith("board/")&&!d.limits)group="risk";
    if(group.startsWith("topic/")&&d.topics?.groups[group.slice(6)]==null)group=d.topics?.groups["涨停专题"]?"topic/涨停专题":"risk";
    const grades=Object.keys(g).filter(k=>/^\d+$/.test(k)).map(Number);
    const summary=historical?"历史复算 · 末日名册，存在幸存者偏差。宽度统计须当日及此前连续 22 根日线，专题名单独立，按未复权相邻收盘观察，不是全市场原判。":"同批收盘记录 · 逐股限价与连续可比母榜，非竞价入选";
    const button=(id,label,n)=>`<button data-cohort="${esc(id)}" aria-pressed="${group===id}" ${n==null?"disabled":""}>${esc(label)} ${fmt(n)}</button>`;
    const promotions=n=>a?.[n]?`${n} 进 ${n+1} · ${a[n].promoted}/${a[n].total} · ${moodPct(a[n].rate??a[n].pct)}`:`${n} 进 ${n+1} · 无可核分母`;
    const high=a?Object.entries(a).filter(([n])=>Number(n)>=3):[];
    root.innerHTML=`<div class="section-head"><h2>短线情绪周期 · ${esc(d.day)}</h2>
      <div class="periods">${[20,all.length].filter((n,i)=>!i||n>20).map(n=>`<button data-span="${n}" aria-pressed="${span===n}">近 ${Math.min(n,all.length)} 日</button>`).join("")}</div></div>
      <small>${summary}</small>
      <div class="periods"><button data-point="${cursor-1}" ${cursor<=all.length-points.length?"disabled":""}>前一日</button>
      <select aria-label="周期交易日">${points.map((t,j)=>`<option value="${all.length-points.length+j}" ${t===d?"selected":""}>${esc(t.day)}</option>`).reverse().join("")}</select>
      <button data-point="${cursor+1}" ${cursor===all.length-1?"disabled":""}>后一日</button></div>
      <div class="cycle-grid">
        <section><h3>连板高度与梯队</h3>
        ${historical?(d.limits?`<p>原报样本最高 ${fmt(d.limits.high)} 板 · 收盘达上限 ${d.limits.groups["收盘达上限"]??0} 只 · 下限 ${d.limits.groups["收盘达下限"]??0} 只</p>`:`<p>当日无通达信逐股限价。扶摇专题最高 ${fmt(d.topics?.high)} 板</p>`)+chart("扶摇专题最高板",points.map(x=>x.topics?.high),Math.max(1,...points.map(x=>x.topics?.high||0))):
        chart("最高板数",points.map(x=>x.height),Math.max(1,...points.map(x=>x.height||0)))+
        `<p>最高 ${fmt(d.height)} · 涨停 ${fmt(d.sealed)} · 跌停 ${fmt(d.down_limit)} · 触板未封 ${fmt(d.opened)}</p>`}
        ${historical?chart("独立观察 · 前高收跌家数",points.map(x=>x.risk_count),Math.max(1,...points.map(x=>x.risk_count||0))):""}
        <small>日线不能证明炸板或回封，另查逐股分时轨迹。</small></section>
        <section><h3>晋级率与接力风险</h3>
        ${historical?chart("同源首板次日连续上榜家数",points.map(x=>x.topics?.continued?(x.topics.continued[1]??0):null),Math.max(1,...points.map(x=>x.topics?.continued?.[1]||0)))+
          chart("独立观察 · 收跌占比 %",points.map(x=>x.count?100*x.down/x.count:null),100):
          chart("一进二 %",points.map(x=>rate(x,1)),100)+chart("二进三 %",points.map(x=>rate(x,2)),100)}
        <p>${historical?"仅样本延续 · ":""}${promotions(1)}<br>${promotions(2)}</p>
        ${high.length?"昨三板及以上未延续 "+high.reduce((v,[,x])=>v+x.total-x.promoted,0)+" 只":"高位接力成败待核"}
        <small> ${historical?"不作正式晋级率，母榜见下方专题":d.excluded?"前日封板 "+d.mother+" 只，母榜排除 "+esc(Object.entries(d.excluded).map(([k,n])=>k+" "+n).join("、")||"0 只"):d.conflict?"前日梯队记录冲突":"无可核前日梯队"}</small></section>
        <section><h3>情绪与赚钱效应</h3>${chart("收涨占比 %",points.map(x=>x.breadth),100)}
        <p>${historical?"样本":"接力"}温度 · ${esc(d.level||"未确认")}　阶段 · ${esc(d.phase||"未确认")}</p>
        <p>中位 ${moodPct(d.middle)} · 下十分位 ${moodPct(d.tail)} · 量变 ${moodPct(d.volume)}</p>
        <small>${historical?"上涨面、中位数和下十分位对比此前 20 日，同档才定温。量能单列，接力情绪待核。":"接力按晋级、溢价、回撤和封板证据另判。"}</small></section>
      </div>
      <small>${esc(points[0].day)} 至 ${esc(points.at(-1).day)} · 点击柱形联动，圆点表示缺证。各图纵轴独立。</small>
      ${historical?providerPanel(d.topics,button)+boardInfo(d.limits,button):""}
      <div class="periods">${historical?button("up","收涨",d.up)+button("flat","收平",d.flat)+button("down","收跌",d.down)+button("risk","前高收跌",d.risk_count):
        [...new Set([1,2,3,...grades])].map(n=>button(String(n),n===1?"首板":n+" 板",g[n]?.length??(d.height!=null?0:null))).join("")+
        Object.keys(g).filter(k=>!/^[0-9]+$/.test(k)).map(k=>button(k,k,g[k].length)).join("")}</div>
      ${historical?"<small>前高收跌指昨天收于此前 20 日最高收盘，今天回落。行业为末日归属，个股当日风险、消息和资金待核。</small>":'<button data-frozen>查看当日冻结复盘和轨迹 →</button>'}
      <div class="periods"><input type="search" aria-label="周期名单筛选" placeholder="名称、代码、行业或题材" maxlength="32" value="${esc(query)}"><button data-filter>筛选名单</button><button data-reset>清空条件</button>
        ${group.startsWith("topic/")?`<select aria-label="专题排序" data-sort>${opts(orders,order)}</select>
        <select aria-label="角色开板与风险" data-where>${opts(filters,where)}</select>`:""}</div>
      <div class="cycle-detail" aria-live="polite"></div>`;
    if(group.startsWith("topic/归因 · ")){
      const active=root.querySelector("button[data-cohort][aria-pressed=true]");
      if(active?.closest("details"))active.closest("details").open=true;
    }
    root.querySelector("select").onchange=e=>choose(Number(e.target.value));
    root.querySelector("input").onkeydown=e=>{if(e.key==="Enter")filter()};
    for(const node of root.querySelectorAll("[data-sort],[data-where]"))node.onchange=()=>{
      order=root.querySelector("[data-sort]").value;where=root.querySelector("[data-where]").value;filter();
    };
    load();
  }
  function choose(i){cursor=i;start=0;draw()}
  function filter(){query=root.querySelector("input").value.trim();start=0;load()}
  async function load(){
    request?.abort();
    const r=new AbortController();request=r;
    const d=all[cursor], box=root.querySelector(".cycle-detail");
    box.textContent="正在核对当日名单…";
    try{
      let rows,count;
      if(historical){
        const q=new URLSearchParams({day:d.day,group,query,start});
        if(group.startsWith("topic/")){q.set("order",order);q.set("where",where)}
        try{sessionStorage.setItem(storeKey,JSON.stringify({day:d.day,order,where,query,group,start,generation:source.generation,until:accessState.expires_at}))}catch{}
        const res=await apiFetch("/api/history-cycle?"+q,{cache:"no-store",signal:r.signal});
        if(!res.ok)throw Error();
        const data=await res.json();
        if(data.generation!==source.generation||data.day!==d.day)throw Error();
        ({rows,count}=data);
      }else{
        if(!d.groups?.[group]&&!(d.height!=null&&/^\d+$/.test(group))){box.textContent="本档证据不足";return}
        const matches=(d.groups[group]||[]).map(code=>({code,...d.stocks[code]})).filter(x=>[x.code,x.name,x.sector].some(v=>v?.includes(query)));
        count=matches.length;rows=matches.slice(start,start+15);
      }
      if(r.signal.aborted||!box.isConnected)return;
      box.innerHTML=`<p>${esc(d.day)}${/^(topic|board)\//.test(group)?" · "+esc(group.slice(6)):""} · 匹配 ${count} 只 · ${count?start+1:0}–${start+rows.length}</p>`+
        rows.map(x=>`<details><summary>${esc(x.name||"名称待核")} · ${esc(x.code)}　收 ${esc(x.price)}　${esc(x.sector||"行业待核")}</summary>
        ${historical?x.provider?providerDetail(x):x.observation?limitNotes(x)+(x.bars.length?"<small>截至所选日 · "+x.bars.length+" 根日 K"+(x.bars.length<20?" · 短窗口，历史不足":"")+"</small>"+cycleCandles(x.bars):"<p>同口径连续日 K 待核</p>"):`<p>前一收盘 ${esc(x.prior)} · 变化 ${moodPct(x.change)} · 截至所选日的 20 根日 K</p>${cycleCandles(x.bars)}`:
          `<p>${esc(x.reasons.join("、")||"涨跌原因待核")} · ${esc(x.risk.map(t=>t[0]+" "+(t[2]||"待核")).join("、")||"风险待核")}</p>`}
        </details>`).join("")+
        `<div class="periods"><button data-step="-15" ${!start?"disabled":""}>名单上页</button><button data-step="15" ${start+15>=count?"disabled":""}>名单下页</button></div>`;
    }catch{if(!r.signal.aborted)box.textContent="名单不可读或版本变化，请刷新核对。"}
  }
  root.onclick=e=>{
    const b=e.target.closest("button");if(!b||b.disabled)return;
    if(b.dataset.span){span=Number(b.dataset.span);choose(Math.max(cursor,all.length-span))}
    if(b.dataset.point)choose(Number(b.dataset.point));
    if(b.dataset.cohort){group=b.dataset.cohort;where=filters[0];start=0;query="";draw()}
    if(b.dataset.industryFilter){group="board/收盘达上限";query=b.dataset.industryFilter;start=0;draw()}
    if(b.hasAttribute("data-reset")){order=orders[0];where=filters[0];query="";start=0;draw()}
    if(b.hasAttribute("data-filter"))filter();
    if(b.dataset.step){start+=Number(b.dataset.step);load()}
    if(b.hasAttribute("data-frozen")){
      const d=all[cursor];
      reviewSelection=JSON.stringify([d.day,d.mode,d.batch]);navigate("review");
    }
  };
  draw();
}

function relayPanel(box,m,home){
  const d=m?.relay_review;
  if(!d||!d.items.length)return;
  const pane=document.createElement("section");
  pane.className="check";pane.dataset.cardId="relay-focus";
  const amt=n=>n==null?"待核":(Number(n)/10000).toFixed(1)+" 万元";
  const yes=x=>x==null?"待核":x?"是":"否";
  const ranked=d.items.filter(x=>x.verify);
  pane.innerHTML=`<h3>接力优选观察 · ${esc(d.day)} 收盘复算</h3>
    <p>优先关注 ${ranked.length} / 3 · 等待确认 ${d.counts["等待确认"]||0} · 风险或偏好排除 ${d.counts["风险或偏好排除"]||0}</p>
    <p>${ranked.length?ranked.map(x=>esc(x.name)+" · "+esc(x.lane)).join(" ／ "):"没有同时通过偏好、题材角色和压力复核的对象。"} 收涨与晋级概率暂不可估。专题实收 ${esc(stamp(d.received))}</p>
    <details ${home?"":"open"}><summary>上涨概率精选 · 查看两档筛选与排除依据</summary>
    <p>全市场历史样本 ${esc(d.level||"待核")} · ${esc(d.phase||"方向待核")} · 量变 ${moodPct(d.volume)} · 原报最高 ${d.height??"待核"} 板。
    ${Object.entries(d.rates||{}).map(([n,x])=>"昨"+n+"板延续 "+x.promoted+"/"+x.total+"，未延续 "+(x.total-x.promoted)).join(" ／ ")}。延续率不代表个股概率。</p>
    <p>沪深主板 50–150 亿，30 至不足 50 亿只查活跃备选。优先核验还需同归因组龙头或中军、收盘不低于此前 20 日高点、有效封单与换手。按同组持续天数、封单额占峰值依次核验，最多三只。归因来自原报，不证明消息、补涨或净流入。</p>
    <p>收涨需适用前收，晋级需两日合法限价与母榜，收益、下行和盈亏比需可成交价、隔日退出约束及费用。目前缺冻结预测与独立验证，模型未启用，区间与概率排序停用。</p>
    <div class="periods"><select aria-label="接力分档"><option value="">全部母榜</option><option>一进二</option><option>二进三</option></select>
    <select aria-label="接力状态"><option value="">全部状态</option><option>优先关注</option><option>等待确认</option><option>风险或偏好排除</option><option>小市值活跃备选</option></select>
    <input aria-label="接力证券" placeholder="名称、代码、题材" type="search"></div>
    <div data-list></div><div class="periods"><button>上页</button><button>下页</button></div></details>`;
  box.prepend(pane);
  const [lane,state]=pane.querySelectorAll("select"),q=pane.querySelector("input");
  const [prev,next]=pane.querySelectorAll("button"), list=pane.querySelector("[data-list]");
  let start=0;
  function draw(){
    const found=d.items.filter(x=>(!lane.value||x.lane===lane.value)&&(!state.value||x.state===state.value||
      (state.value==="小市值活跃备选"&&!x.excluded.length&&x.pending.includes(state.value)))&&
      (x.code+x.name+(x.topic||"")).toLowerCase().includes(q.value.trim().toLowerCase()));
    prev.disabled=!start;next.disabled=start+10>=found.length;
    list.innerHTML=`<p>匹配 ${found.length} 只 · ${found.length?start+1:0}–${Math.min(start+10,found.length)}</p>`;
    for(const x of found.slice(start,start+10)){
      const el=document.createElement("details"),t=x.tech;
      el.innerHTML=`<summary>${esc(x.lane+" · "+x.name+" "+x.code)} · ${esc(x.price)} 元 · ${esc(x.state)} · ${esc(x.excluded[0]||x.pending[0]||"仅供核验")}</summary>
        <p>${esc([...x.excluded,...x.pending].join(" ／ ")||"符合收盘观察条件，风险未核清")}</p>
        <p>市值 ${x.cap==null?"待核":x.cap.toFixed(2)+" 亿"} · 换手 ${x.turnover??"待核"}% · ${x.shares??"待核"} 股 · ${amt(x.amount)}</p>
        <p>同组 ${esc(x.tags.map(a=>a.name+" 样本"+a.role+"，"+a.count+" 股，连续 "+a.days+" 日").join(" ／ ")||"角色待核")} · 原研究命中 ${esc(x.labels.join("、")||"未见记录")}</p>
        <p>三日收盘逐步抬高 ${yes(t.step)} · 三阳 ${yes(t.three)} · 三日原价变化 ${moodPct(t.raw3)}，适用前收待核，不套用趋势涨幅限制。此前区间变化 ${moodPct(t.pre20)} · 前高 ${t.peak??"待核"} 元 · 较前五日均量 ${t.ratio??"待核"} 倍 · 原放量突破 ${yes(t.breakout)}</p>
        <p>次日收涨、晋级概率及可成交收益均暂不可估。公告风险、首末封轨迹和可成交性待核。09:25 核实际撮合价额与同期量，09:30 后核价量承接；风险拦截或承接失败即撤回，失效价待原判。下一交易日结果未到。</p><div></div>`;
      el.ontoggle=async()=>{
        const view=el.querySelector("div");
        if(!el.open||view.textContent)return;
        view.textContent="核对同批日线…";
        try{
          const params=new URLSearchParams({day:d.day,group:"topic/"+x.lane+"观察",query:x.code,start:"0"});
          const res=await apiFetch("/api/history-cycle?"+params,{cache:"no-store"});
          const data=await res.json();
          if(!res.ok||data.generation!==m.generation||data.day!==d.day||data.rows[0]?.code!==x.code)throw Error();
          view.innerHTML=providerDetail(data.rows[0]);
        }catch{view.textContent="批次变化或日线不可读，请刷新核对。"}
      };
      list.append(el);
    }
  }
  lane.onchange=state.onchange=q.oninput=()=>{start=0;draw()};
  prev.onclick=()=>{start-=10;draw()};next.onclick=()=>{start+=10;draw()};draw();
}
