"use strict";
function renderOutbox(area,view){
  $("mode").textContent=view.enabled?"本人私聊已绑定":"未启用";
  $("caption").textContent=view.reason+" · 自动派发默认关闭，过期不补发";
  const groups=new Map();
  for(const item of view.items){
    const identity=item.topic_id||item.signal_id;
    if(!groups.has(identity))groups.set(identity,[]);
    groups.get(identity).push(item);
  }
  const rows=[...groups.values()];
  const stages={window:"本人核准自动范围",queued:"原待审入队",approved:"派发核准",reserved:"占用",started:"派发",outcome:"网关结果登记",receipt:"本人实收核对"};
  const timing=values=>Object.entries(stages).filter(([key])=>values?.[key])
    .map(([key,title])=>title+" "+esc(stamp(values[key]))).join(" · ");
  const links=[];
  const entry=item=>`<div class="check"><b>${esc(item.kind)} · 第 ${item.version} 版</b>
    <span class="badge ${item.state==="已过期"?"no_match":"observe"}">${esc(item.state==="派发中"?"已占用，结果待核":item.state)}</span>
    <p>记录 ${esc(stamp(item.known_at))}　原截止 ${esc(stamp(item.expires_at))}</p>
    ${item.intraday?`<p>${esc(item.change)} · ${esc(item.reasons.join(" · "))}</p>`:""}
    ${item.origin&&!item.topic_id?`<button type="button" class="text-link" data-notice-source="${links.push(item)-1}">查看对应事件与更正 →</button>`:""}
    ${item.timings?.reserved||item.intraday?`<p class="muted">${timing(item.timings)}</p>`:""}
    ${item.last_state&&item.state!==item.last_state?"<small>此前状态 · "+esc(item.last_state)+"</small>":""}</div>`;
  area.innerHTML=`<section class="panel data-panel">
    <div class="section-head"><h2>通知记录</h2><small>按原信号或已订阅事项归并</small></div>
    ${rows.map(([item,...history],i)=>{
      if(item.intraday){
        return `<article class="notice-record"><div class="section-head">
          <b>${esc(item.name)} · ${esc(code(item))} · ${esc(item.phase)}</b>
          <small>盘中信号 ${esc(item.signal_id.slice(0,10))} · 仅本机核对</small></div>
          <p>首次 ${esc(stamp(item.first_at))} · ${price(item.first_price)} 元 · 低于 ${price(item.invalid_below_cny)} 元失效</p>
          ${entry(item)}<details><summary>原判断及此前记录</summary>
          <p>${esc(item.first_reasons.join(" · "))}</p>${history.map(entry).join("")}</details></article>`;
      }
      if(item.topic_id){
        return `<article class="notice-record"><div class="section-head">
          <button class="text-link" data-notice="${i}">${esc(item.kind)} · 查看原件 →</button>
          <small>${esc(item.trade_date)}　仅供本人核对</small></div>
          ${entry(item)}
          <details><summary>本人终端核对编号</summary><code class="topic-ref">${esc(item.topic_id)}</code></details>
          ${history.length?`<details><summary>此前记录 · ${history.length} 条</summary>${history.map(entry).join("")}</details>`:""}
        </article>`;
      }
      const [batch,row]=locateSignal("daily",item.signal_id);
      if(!row||batch.trade_date!==item.trade_date||row.entity_id!==item.entity_id)throw Error();
      return `<article class="notice-record"><div class="section-head">
        <button class="text-link" data-notice="${i}">${esc(row.name)} · ${esc(code(row))} →</button>
        <small>${esc(batch.trade_date)} 原判价 ${price(row.price)} 元</small></div>
        ${entry(item)}${history.length?`<details><summary>此前记录 · ${history.length} 条</summary>${history.map(entry).join("")}</details>`:""}
      </article>`;
    }).join("")||'<p class="empty">暂无待审记录。历史回放和演示不会产生通知。</p>'}
    <p class="muted">网关受理只说明请求已接收。实际送达须有匹配该版本的本人实收依据，状态未知时不会盲目重试。</p>
    </section>`;
  area.onclick=e=>{
    const source=e.target.closest("[data-notice-source]");
    if(source){
      const item=links[Number(source.dataset.noticeSource)];
      showNews({mode:"daily",entity:item.entity_id,origin:item.origin,name:"第 "+item.version+" 版关联"});
      return;
    }
    const b=e.target.closest("[data-notice]");
    if(!b)return;
    const item=rows[Number(b.dataset.notice)][0];
    if(item.topic==="official")return showNews({mode:"daily",entity:item.entity_id,origin:item.origin,name:item.kind});
    if(item.topic==="learning"){
      studyChoice=item.report_id;
      return navigate("learning");
    }
    if(item.topic_id){
      reviewSelection=JSON.stringify([item.trade_date,"daily",item.batch_id]);
      return navigate("review");
    }
    const [batch,row]=locateSignal("daily",item.signal_id);
    if(row)openStock(batch,row,item.version===1?1:4);
  };
}
