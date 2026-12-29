"use strict";
function renderTracking(area,data){
  const {items,alerts}=data;
  $("caption").textContent="本人申报 · 按各自最近一次已核收盘价估值 · 仅本机提示，不连接交易账户";
  const value=(x,unit="")=>x==null?"未知":esc(x)+unit;
  const cash=x=>x==null?"未知":price(x)+" 元";
  const positions={held:"持有",closed:"已申报平仓",unknown:"状态待核"};
  const stockLine=(entry,index)=>{
    const watch=entry.watch, pos=entry.position;
    const [batch,row]=locateSignal(entry.mode,entry.signal_id);
    if(!row||row.entity_id!==entry.entity_id||row.price!==entry.price)throw Error();
    const watchText=watch?[
      watch.above===null?"":"上穿 "+cash(watch.above),
      watch.below===null?"":"下穿 "+cash(watch.below)
    ].filter(Boolean).join(" · "):"";
    const fields=pos?[
      ["申报数量",value(pos.quantity," 股")],["申报可卖",value(pos.sellable," 股")],["单位成本",cash(pos.cost)],
      ["按收盘价估值",cash(entry.market_value)],["浮动盈亏",cash(entry.pnl)],["持仓占比",value(entry.weight_pct,"%")]
    ]:[];
    const pnl=entry.pnl==null?"":Number(entry.pnl)>0?"up":Number(entry.pnl)<0?"down":"";
    return `<article class="position">
      <div class="section-head"><button class="text-link" data-held="${index}">${esc(entry.name)} · ${esc(code(entry))} →</button>
      <span>${watch?"已关注　":""}${pos?positions[pos.status]:""}　${badge(row.status)}</span></div>
      <p>${esc(entry.trade_date)} · ${mode(batch)}　收盘 ${cash(entry.price)}　${entry.expired?"原判已过期":""}</p>
      ${entry.hold?`<button class="event-hold" data-held-news="${index}">${entry.hold==="block"?"关联风险仍在拦截":"关联事件需复核"} · 查情报 →</button>`:""}
      ${watch?`<p class="muted">${watchText||"未设价格提醒"} · 关注变更 ${esc(stamp(watch.known_at))}</p>`:""}
      ${pos?`<div class="holding-fields">${fields.map(([k,v],j)=>`<div><small>${k}</small><strong class="${j===4?pnl:""}">${v}</strong></div>`).join("")}</div>
      <small>申报时点 ${esc(stamp(pos.effective_at))}　盈亏比例 ${value(entry.pnl_pct,"%")} · 未扣费用</small>
      ${pos.sellable===0&&pos.status!=="closed"?'<p class="muted">本人申报可卖量为零，未推定可成交。</p>':""}`:""}
    </article>`;
  };
  area.innerHTML=`<div class="personal-grid"><section class="panel data-panel">
    <div class="section-head"><h2>关注与申报</h2><small>${items.length} 只</small></div>
    ${items.map(stockLine).join("")||'<p class="empty">尚无申报。可在本机添加关注或申报持仓。</p>'}
    <p class="muted">同用途且全部持仓均有同日市值时才显示占比。可卖量仅按本人申报显示，不从持有数量推算。</p>
    </section><section class="panel data-panel"><div class="section-head"><h2>提醒记录</h2><small>未外发</small></div>
    ${alerts.map((a,i)=>`<button class="reminder" data-alert="${i}"><small>${esc(stamp(a.known_at))}</small>
      <b>${esc(a.name)}</b>　${esc(a.title)}<small>关联收盘价 ${cash(a.price)} · 查看原判 →</small></button>`).join("")||'<p class="empty">暂未记录新的变化</p>'}</section></div>`;
  area.onclick=e=>{
    const b=e.target.closest("[data-held],[data-alert],[data-held-news]");
    if(!b)return;
    const d=b.dataset;
    const item=d.alert===undefined?items[Number(d.held??d.heldNews)]:alerts[Number(d.alert)];
    if(d.heldNews!==undefined)return showNews({entity:item.entity_id,mode:item.mode,name:item.name});
    const [batch,row]=locateSignal(item.mode,item.signal_id);
    if(row)openStock(batch,row,item.kind==="event"?4:1);
  };
}
