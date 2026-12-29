"use strict";
const eventLabel={official:"官方事实",report:"媒体报道",rumor:"传闻待核",analysis:"研究解读"};
const actionLabel={publish:"发布",correct:"更正",withdraw:"撤回",resolve:"明确解除"};
const impactLabel={risk:"风险",catalyst:"催化",unknown:"影响待核",resolved:"风险解除"};
let newsFilter=null,currentNewsFilter=null;
function newsCard(e){
  const state=e.hold==="block"?"blocked":"observe";
  const hold=e.hold==="block"?" · 风险拦截持续":e.hold?" · 等待复核":"";
  return `<article class="check news-card">
    <small>${esc(e.trade_date)} · ${eventLabel[e.kind]} · ${esc(e.category)} · ${e.importance==="major"?"重要 · ":""}${actionLabel[e.action]}
      ${e.current?"":" · 历史版本"}</small>
    <h3>${esc(e.title)}</h3>
    <span class="badge ${state}">${impactLabel[e.impact]}${e.current?hold:""}</span>
    <p>关联依据　${esc(e.basis)}</p>
    <p>${esc(e.source)} · <a href="${esc(e.url)}" target="_blank" rel="noopener noreferrer">查看原文 ↗</a></p>
    <small>发布 ${esc(stamp(e.published_at))} · 首次可知 ${esc(stamp(e.known_at))} · 接收 ${esc(stamp(e.received_time))}</small>
  </article>`;
}
function ongoingRisk(row){
  if(!row.event_hold)return "";
  return '<button class="event-hold" data-tab="4">'+(row.event_hold==="block"?"后续情报已触发风险拦截":"后续情报待复核，机会已暂停")+' · 查看依据 →</button>';
}
function showNews(filter){
  newsFilter=filter;
  navigate("events");
}
function renderStockNews(row){
  const current=row.latest_events||[], notices=row.announcement_evidence?.events||[];
  const node=$("evidence");
  node.innerHTML=notices.map(n=>`<div class="check"><small>原判公告 · ${esc(stamp(n.known_at))}</small>
    <h3>${esc(n.title)}</h3></div>`).join("")+current.map(newsCard).join("")+
    (current.length?'<button class="text-link all-news">查看完整更正记录 →</button>':
      '<p class="check muted">暂无后续事件留档，不能据此认定没有风险。</p>');
  const all=node.querySelector(".all-news");
  if(all)all.onclick=()=>showNews({entity:row.entity_id,mode:run.mode,name:row.name});
}
function renderNewsSummary(batch){
  const area=$("news-summary");
  const items=batch.rows.flatMap(r=>(r.latest_events||[]).filter(e=>e.importance==="major"||e.hold).map(e=>[r,e]));
  area.hidden=!items.length;
  if(!items.length)return;
  items.sort((a,b)=>Date.parse(b[1].known_at)-Date.parse(a[1].known_at));
  const [r,e]=items[0];
  area.innerHTML=`<button class="panel news-strip"><b>本批重要情报 · ${items.length} 条</b>
    <span>${esc(r.name)}　${esc(e.title)}</span><span class="text-link">查看 →</span></button>`;
  area.onclick=()=>showNews({batch:batch.batch_id,day:batch.trade_date,mode:batch.mode,name:"本批",linked:new Set(items.map(x=>x[1].signal_id))});
}
function sectorNews(batch,members){
  return batch.rows.filter(r=>members.includes(r.entity_id)).flatMap(r=>(r.latest_events||[]).map(e=>
    `<button class="sector-news" data-news-stock="${batch.rows.indexOf(r)}">${esc(r.name)} · ${eventLabel[e.kind]}　${esc(e.title)} →</button>`)).join("");
}
function locateSignal(mode,signal){
  for(const batch of runs){
    if(batch.mode!==mode)continue;
    const row=batch.rows.find(r=>r.signal_id===signal);
    if(row)return [batch,row];
  }
  return [];
}
function renderEvents(area,timeline){
  const filter=currentNewsFilter=newsFilter;
  newsFilter=null;
  $("caption").textContent="按首次可知时间查看 · 事实、报道、传闻与解读分开 · 仅显示有来源的本机事件";
  const groups=new Map();
  for(const e of timeline){
    const [batch,row]=locateSignal(e.mode,e.signal_id);
    if(!row||row.entity_id!==e.entity_id||row.sector!==e.sector||batch.trade_date!==e.trade_date)continue;
    if(filter?.origin&&(filter.origin.signal_id!==e.signal_id||filter.origin.root_id!==e.root_id))continue;
    if(filter&&(filter.mode!==e.mode||filter.entity&&filter.entity!==e.entity_id||
      filter.batch&&(filter.batch!==batch.batch_id||filter.day!==e.trade_date)&&!filter.linked.has(e.signal_id)))continue;
    const key=[e.mode,e.signal_id,e.root_id].join("/");
    if(!groups.has(key))groups.set(key,{batch,row,versions:[]});
    groups.get(key).versions.push(e);
  }
  const chains=[...groups.values()];
  area.innerHTML=`<section class="data-panel panel"><div class="section-head"><h2>${esc(filter?.name||"全部")} · 事件时间线</h2>
    ${filter?'<button class="text-link" id="news-all">查看全部</button>':""}
    <label class="search"><input id="news-search" type="search" placeholder="搜索证券、板块或标题" aria-label="搜索证券、板块或标题"></label></div>
    <div class="periods" id="news-kind"></div><div id="news-list"></div></section>`;
  let kind="all";
  function filterNews(){
    const text=$("news-search").value.toLowerCase().trim();
    $("news-kind").innerHTML=Object.entries({all:"全部",...eventLabel}).map(([k,name])=>
      `<button data-kind="${k}" aria-pressed="${kind===k}">${name}</button>`).join("");
    $("news-list").innerHTML=chains.map(({batch,row,versions},i)=>{
      const active=versions.find(e=>e.current);
      if(!active||kind!=="all"&&active.kind!==kind)return "";
      if(![row.name,code(row),row.sector,...versions.map(e=>e.title)].some(t=>t.toLowerCase().includes(text)))return "";
      const older=versions.filter(e=>!e.current);
      const linked=e=>filter?.origin?.event_id===e.event_id;
      const card=e=>(linked(e)?"<b>本版通知依据</b>":"")+newsCard(e);
      return `<div class="news-chain"><div class="section-head">
        <button class="text-link" data-news="${i}">${esc(row.name)} · ${esc(row.sector)} →</button>
        <small>关联 ${esc(batch.trade_date)}　${mode(batch)}</small></div>${card(active)}
        ${older.length?`<details ${older.some(linked)?"open":""}><summary>前序记录 · ${older.length} 条</summary>${older.map(card).join("")}</details>`:""}
        </div>`;
    }).join("")||'<p class="empty">没有匹配的已关联事件。缺少记录不代表没有风险。</p>';
  }
  if(filter)$("news-all").onclick=()=>showNews(null);
  $("news-kind").onclick=e=>{const node=e.target.closest("[data-kind]");if(node){kind=node.dataset.kind;filterNews();}};
  $("news-search").oninput=filterNews;
  $("news-list").onclick=e=>{
    const target=e.target.closest("[data-news]");
    if(target){const {batch,row}=chains[Number(target.dataset.news)];openStock(batch,row,4);}
  };
  filterNews();
}
