"use strict";
function renderOutbox(area,view){
  $("mode").textContent="仅本机";
  $("caption").textContent=view.reason+" · 待审核记录不会自动发送，过期不补发";
  const groups=new Map();
  for(const item of view.items){
    if(!groups.has(item.signal_id))groups.set(item.signal_id,[]);
    groups.get(item.signal_id).push(item);
  }
  const rows=[...groups.values()];
  const entry=item=>`<div class="check"><b>${esc(item.kind)}</b>
    <span class="badge ${item.state==="已过期"?"no_match":"observe"}">${esc(item.state)}</span>
    <p>记录 ${esc(stamp(item.known_at))}　原截止 ${esc(stamp(item.expires_at))}</p>
    ${item.last_state&&item.state!==item.last_state?"<small>此前状态 · "+esc(item.last_state)+"</small>":""}</div>`;
  area.innerHTML=`<section class="panel data-panel">
    <div class="section-head"><h2>通知记录</h2><small>按同一证券、交易日和原有效窗口归并</small></div>
    ${rows.map(([item,...history],i)=>{
      const [batch,row]=locateSignal("daily",item.signal_id);
      if(!row||batch.trade_date!==item.trade_date||row.entity_id!==item.entity_id)throw Error();
      return `<article class="notice-record"><div class="section-head">
        <button class="text-link" data-notice="${i}">${esc(row.name)} · ${esc(code(row))} →</button>
        <small>${esc(batch.trade_date)} 原判价 ${price(row.price)} 元</small></div>
        ${entry(item)}${history.length?`<details><summary>此前记录 · ${history.length} 条</summary>${history.map(entry).join("")}</details>`:""}
      </article>`;
    }).join("")||'<p class="empty">暂无正式日线待审记录，历史、研究和演示不会产生通知。</p>'}
    <p class="muted">网关受理只说明请求已接收。实际送达须有匹配该版本的本人实收依据，状态未知时不会盲目重试。</p>
    </section>`;
  area.onclick=e=>{
    const b=e.target.closest("[data-notice]");
    if(!b)return;
    const item=rows[Number(b.dataset.notice)][0];
    const [batch,row]=locateSignal("daily",item.signal_id);
    if(row)openStock(batch,row,item.version===1?1:4);
  };
}
