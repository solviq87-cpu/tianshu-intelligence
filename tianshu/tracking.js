"use strict";
function renderTracking(area,data){
  const {items,alerts,intraday}=data;
  const observations=new Map((intraday?.rows||[]).map(r=>[r.signal_id,r]));
  $("caption").textContent="本人申报 · 盘中观测与收盘留档分列 · 仅本机提示，不连接交易账户";
  const value=(x,unit="")=>x==null?"未知":esc(x)+unit;
  const cash=x=>x==null?"未知":price(x)+" 元";
  const positions={held:"持有",closed:"已申报平仓",unknown:"状态待核"};
  const tone=x=>x==null?"":Number(x)>0?"up":Number(x)<0?"down":"";
  const current=entry=>{
    const r=observations.get(entry.signal_id);
    if(!r||entry.mode!=="daily")return "";
    if(r.entity_id!==entry.entity_id||r.name!==entry.name)throw Error();
    const risk=r.risks.length?`<p class="muted">${esc(r.risks.join(" · "))}</p>`:"";
    if(r.price==null)return `<p>盘中估值暂停 · ${esc(r.status)}</p>${risk}`;
    return `<p><b>${r.kind==="matched"?"开盘撮合":"盘中成交"} ${cash(r.price)}</b> · ${esc(r.status)}</p>
      <small>${esc(r.source)} · 行情 ${esc(clock(r.source_time))} · 接收 ${esc(clock(r.received_time))}</small>
      <div class="holding-fields live-values">
        <div><small>盘中市值</small><strong>${cash(r.market_value)}</strong></div>
        <div><small>盘中盈亏</small><strong class="${tone(r.pnl)}">${cash(r.pnl)}</strong></div>
        <div><small>持仓占比</small><strong>${value(r.weight_pct,"%")}</strong></div>
      </div>
      <small>当日申报可卖 ${value(r.sellable," 股")} · ${esc(r.sellable_status)} · 未扣费用</small>${risk}`;
  };
  const summary=intraday?`<section class="panel data-panel holding-summary">
    <div class="section-head"><h2>盘中持仓</h2><small>核对时点 ${esc(stamp(intraday.checked_at))}</small></div>
    <p>${intraday.valued} / ${intraday.total} 只可估值 · 其中 ${intraday.timely_count} 只核对时满足报价时效</p>
    ${intraday.unavailable?`<p>${esc(intraday.unavailable)}</p>`:""}
    ${intraday.complete?`<p>组合市值 ${cash(intraday.market_value)} · 浮动盈亏 <b class="${tone(intraday.pnl)}">${cash(intraday.pnl)}</b></p>`:
      '<p class="muted">持仓量或盘中价格不全，暂停计算组合总额和占比。</p>'}
    </section>`:"";
  const stockLine=(entry,index)=>{
    const watch=entry.watch, pos=entry.position;
    const [batch,row]=locateSignal(entry.mode,entry.signal_id);
    if(!row||row.entity_id!==entry.entity_id||row.price!==entry.price)throw Error();
    const watchText=watch?[
      watch.above===null?"":"上穿 "+cash(watch.above),
      watch.below===null?"":"下穿 "+cash(watch.below)
    ].filter(Boolean).join(" · "):"";
    const fields=pos?[
      ["申报数量",value(pos.quantity," 股")],["原申报可卖",value(pos.sellable," 股")],["单位成本",cash(pos.cost)],
      ["按收盘价估值",cash(entry.market_value)],["浮动盈亏",cash(entry.pnl)],["持仓占比",value(entry.weight_pct,"%")]
    ]:[];
    const pnl=tone(entry.pnl);
    return `<article class="position">
      <div class="section-head"><button class="text-link" data-held="${index}">${esc(entry.name)} · ${esc(code(entry))} →</button>
      <span>${watch?(watch.unmatched_name||watch.basis_change?"关注待核　":"已关注　"):""}${pos?(pos.unmatched_name||pos.basis_change?"持仓待核":positions[pos.status]):""}</span></div>
      ${watch?.unmatched_name?`<p>原关注名称为「${esc(watch.unmatched_name)}」，暂停价格提醒。核实后请重新申报关注。</p>`:""}
      ${pos?.unmatched_name?`<p>原持仓名称为「${esc(pos.unmatched_name)}」，暂停估值。核实后请重新申报持仓。</p>`:""}
      ${watch?.basis_change?`<p class="warning">${esc(watch.basis_change)} 起价格口径待核，暂停价格提醒。请按最新收盘记录重新设置提醒价。</p>`:""}
      ${pos?.basis_change?`<p class="warning">${esc(pos.basis_change)} 起暂停估值。请核对权益变动，按最新收盘记录重新申报数量、成本及可卖量。</p>`:""}
      ${entry.watch_risks?.length?`<p class="warning">自选风险 · ${esc(entry.watch_risks.join(" · "))}
        <small>核对时点 ${esc(stamp(entry.watch_checked_at))}</small></p>`:""}
      ${current(entry)}
      <p>${esc(entry.trade_date)} · ${mode(batch)}　收盘 ${cash(entry.price)}</p>
      <p>原判 ${badge(entry.status)} ${entry.expired?" · 已过期":""}</p>
      ${row.sector_warnings?.length?`<p class="warning">板块风险待复核 · ${esc(row.sector_warnings.join(" · "))}</p>`:""}
      ${row.session_warning?`<p class="warning">${esc(row.session_warning)}</p>`:""}
      ${entry.hold?`<button class="event-hold" data-held-news="${index}">${entry.hold==="block"?"关联风险仍在拦截":"关联事件需复核"} · 查情报 →</button>`:""}
      ${watch?`<p class="muted">${watch.basis_change?"原申报 ":""}${watchText||"未设价格提醒"} · 关注变更 ${esc(stamp(watch.known_at))}</p>`:""}
      ${pos?`<div class="holding-fields">${fields.map(([k,v],j)=>`<div><small>${k}</small><strong class="${j===4?pnl:""}">${v}</strong></div>`).join("")}</div>
      <small>申报时点 ${esc(stamp(pos.effective_at))}　盈亏比例 ${value(entry.pnl_pct,"%")} · 未扣费用</small>
      ${pos.sellable===0&&pos.status!=="closed"?'<p class="muted">原申报可卖量为零，未推定可成交。</p>':""}`:""}
    </article>`;
  };
  area.innerHTML=summary+`<div class="personal-grid"><section class="panel data-panel">
    <div class="section-head"><h2>关注与申报</h2><small>${items.length} 只</small></div>
    ${items.map(stockLine).join("")||'<p class="empty">尚无申报。可在本机添加关注或申报持仓。</p>'}
    <p class="muted">同用途且全部持仓均有同日市值时才显示占比。可卖量仅按本人申报显示，不从持有数量推算。</p>
    </section><section class="panel data-panel"><div class="section-head"><h2>提醒记录</h2><small>未外发</small></div>
    ${alerts.map((a,i)=>`<button class="reminder" data-alert="${i}"><small>${esc(stamp(a.known_at))}</small>
      <b>${esc(a.name)}</b>　${esc(a.title)}<small>${a.intraday?"盘中实收 · 源时刻 "+esc(clock(a.source_time))+" · ":"关联收盘价 "}${cash(a.price)} · 查看原判 →</small></button>`).join("")||'<p class="empty">暂未记录新的变化</p>'}</section></div>`;
  area.onclick=e=>{
    const b=e.target.closest("[data-held],[data-alert],[data-held-news]");
    if(!b)return;
    const d=b.dataset;
    const item=d.alert===undefined?items[Number(d.held??d.heldNews)]:alerts[Number(d.alert)];
    if(d.heldNews!==undefined)return showNews({entity:item.entity_id,mode:item.mode,name:item.name});
    const [batch,row]=locateSignal(item.mode,item.signal_id);
    if(row)openStock(batch,row,item.kind==="event"?4:1);
  };
  if(intraday?.live||items.some(entry=>entry.watch_risks?.length))return 5000;
}
