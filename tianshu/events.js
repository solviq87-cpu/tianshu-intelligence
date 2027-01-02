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

// Independent observations. Do not attach a signal or clear any risk here.
let briefQuery={date:"",category:"",text:"",start:0};
function restoreBriefPage(){
  const key="ts-news-view";
  try{
    const saved=JSON.parse(sessionStorage.getItem(key));
    sessionStorage.removeItem(key);
    if(saved?.until&&saved.until===sessionView()&&performance.getEntriesByType("navigation")[0]?.type==="reload"&&
       Date.now()>=saved.at&&Date.now()-saved.at<60000&&Number.isSafeInteger(saved.start)&&saved.start>=0&&saved.start%15===0&&
       [saved.date,saved.category,saved.text].every(s=>typeof s==="string"&&s.length<=128)){
      section="events";briefQuery=saved;
    }
  }catch{}
  window.addEventListener("pagehide",()=>{
    try{
      sessionStorage.removeItem(key);
      if(!exiting&&section==="events"&&accessState?.state==="paired"&&$("brief-day"))
        sessionStorage.setItem(key,JSON.stringify({...briefQuery,at:Date.now(),until:sessionView()}));
    }catch{}
  });
}
const briefOrigins={"flash-list":"财经快讯","stock-timeline-list":"个股分时新闻","notice-list":"公告列表","notice-detail":"公告解读"};
function briefDate(x){
  return (x.published_at||x.created_at||x.published_date||"").slice(0,10);
}
function briefTime(x){
  const received=esc(stamp(x.received_time));
  return (x.published_at?"发布 "+esc(stamp(x.published_at)):x.created_at?
    "创建 "+esc(stamp(x.created_at))+" · 更新 "+esc(stamp(x.updated_at))+" · 发布时间未提供":
    (x.origin==="notice-list"?"公告日期 "+esc(x.published_date||"未提供"):"个股新闻")+" · 发布时刻未提供")+" · 实收 "+received;
}
function briefStory(x){
  const symbol=x.entity_id?x.entity_id.slice(-6)+"."+x.entity_id.slice(0,2):null;
  const note=x.correction?"更正或澄清线索，暂停沿用原说法":x.caution?"消息待核":x.origin==="notice-list"?
    "公告索引，原文以披露为准":"媒体报道，未独立核实";
  return `<details class="check"><summary>${x.major?"重点 · ":""}${esc(x.title)}</summary>
    <p>${esc(x.categories.join("／"))} · ${note} · ${esc(briefOrigins[x.origin])}</p>
    <p>同花顺扶摇 ${esc(x.source||"")} · <a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">查看原文 ↗</a></p>
    <p>${briefTime(x)}（北京）</p>
    ${x.earlier.length?`<p>本机首次接收 ${esc(stamp(x.first_seen))}</p>`+x.earlier.map(v=>"<p>前版 · "+esc(v.title)+" · "+briefTime(v)+"</p>").join(""):""}
    ${x.analysis?"<p>同序号公告解读 · "+esc(x.analysis.topics.join("、")||"未提供主题")+" · 实收 "+esc(stamp(x.analysis.received_time))+"。解读不能代替公告原文。</p>":""}
    ${symbol?`<button data-brief-stock="${esc(symbol)}">查看关联证券 ${esc(symbol)} →</button><small> 关联依据为本次单股查询，非涨跌归因。</small>`:""}
    ${x.prior_topic?"<p>原报道涉及海湾局势，本条为同一记录的后续更正。</p>":x.topic?"<p>关联依据为标题出现伊朗、波斯湾或霍尔木兹。报道聚类不等于事实互证。</p>":""}</details>`;
}
function gulfWatch(items){
  if(!items.length)return "";
  if(items.some(x=>x.correction))return `<div class="check"><b>海湾局势 · 有更正或澄清，暂停板块推断</b>
    <p>按标题归组，需逐条核对。更正不代表整组报道均已撤回。</p>
    <details><summary>查看关联报道与时间</summary>${items.map(briefStory).join("")}</details></div>`;
  const sector=(name,why)=>`<button class="text-link" data-brief-sector="${name}">${name} →</button> ${why}`;
  return `<div class="check"><b>海湾局势 · 风险观察 · ${items.length} 条关联报道</b>
    <p>按标题归组，未经独立核实。以下是待验证假设，行业名单来自历史样本，不是受益股或正式信号。</p>
    <p>${sector("油气开采","核对原油供给与油价")}　${sector("石油化工","观察原料成本与价差")}<br>
    ${sector("航运港口","核对航道、运费及保险成本")}　${sector("贵金属","观察避险需求与美元变化")}</p>
    <p>下次开盘前核对最新澄清、原油及黄金实报。09:25 看实际撮合，开盘后核同向广度和成交。消息撤回、价格背离或风险拦截时停止沿用。外围同钟行情未在此核实。</p>
    <details><summary>查看关联报道与时间</summary>${items.map(briefStory).join("")}</details></div>`;
}
async function marketBrief(page){
  const host=$("market-brief");
  if(!host)return;
  host.hidden=true;host.replaceChildren();
  host.fetcher?.abort();
  if(!["overview","events","review","market"].includes(page)||accessState?.state!=="paired")return;
  const req=new AbortController();host.fetcher=req;
  try{
    const res=await apiFetch("/api/market-news",{cache:"no-store",signal:req.signal});
    if(!res.ok)throw Error();
    const data=await res.json();
    if(req.signal.aborted||section!==page||exiting)return;
    const all=data.items, days=[...new Set(all.map(briefDate).filter(Boolean))].sort().reverse();
    const dates=days[0], recent=all.filter(x=>briefDate(x)===dates);
    const topics=recent.filter(x=>x.topic);
    const top=recent.filter(x=>x.major);
    const archive=page==="events";
    if(!all.length&&!archive&&!data.damaged)return;
    host.hidden=false;
    host.innerHTML=`<div class="section-head"><h2>${archive?"市场情报 · 独立观察":"近期重大情报"} · ${esc(dates||"无可核日期")}</h2>
      ${archive?"":'<button data-open-news>全部情报 →</button>'}</div>
      <small>按标题归类 · 最近实收 ${esc(data.receipts.map(r=>r.received).sort().slice(-1).map(stamp).join("")||"无记录")}（北京）。仅供观察，不能解除公告风险。</small>
      ${data.damaged?"<p>部分回执校验失败，保留已核记录。</p>":""}
      ${page==="review"?"<p>本区是后续市场观察，未写入此前收盘原判。原判事件与盘后版本按信号另列。</p>":""}
      ${archive?`<details><summary>本机接口回执与隔离原因</summary>${data.receipts.map(r=>`<p>${briefOrigins[r.kind]} · 返回 ${r.count} 条 · 观察采用 ${r.accepted} 条 · 实收 ${esc(stamp(r.received))}
        ${r.excess?" · 超出请求条数未采用 "+r.excess:""}${Object.entries(r.errors).map(([k,v])=>" · "+esc(k)+" "+v+" 条").join("")}</p>`).join("")||"暂无接收记录"}</details>
        <label>消息日期 <select id="brief-day"><option value="">全部日期</option>${days.map(d=>"<option>"+esc(d)+"</option>").join("")}</select></label>
        <label>情报分类 <select id="brief-category"><option value="">全部分类</option>${["政策","宏观","行业","公司","业绩","风险","快讯"].map(k=>"<option>"+k+"</option>").join("")}</select></label>
        <input type="search" id="brief-text" maxlength="128" placeholder="标题或代码" aria-label="情报标题或代码">
        <button id="brief-reset">清空筛选</button><small>日期优先按发布时间，快讯用创建日，公告用披露日。按同一来源编号合并版本。</small>
        <div id="brief-list"></div><button id="brief-prev">上一页情报</button> <button id="brief-next">下一页情报</button>`:
        top.slice(0,2).map(briefStory).join("")||"<p>最近一批没有匹配重点标签，不能排除其他风险。</p>"}
      ${archive?'<button data-brief-review>复盘与次日观察 →</button>':gulfWatch(topics)}`;
    if(archive){
      const day=$("brief-day"),kind=$("brief-category"),field=$("brief-text");
      day.value=briefQuery.date;kind.value=briefQuery.category;field.value=briefQuery.text;
      function draw(reset){
        const text=field.value.trim().toLowerCase();
        const hits=all.filter(x=>(!day.value||briefDate(x)===day.value)&&(!kind.value||x.categories.includes(kind.value))&&
          (!text||[x.title,x.entity_id,x.source].some(s=>s?.toLowerCase().includes(text))));
        const start=reset||briefQuery.start>=hits.length?0:briefQuery.start;
        briefQuery={date:day.value,category:kind.value,text:field.value,start};
        const gulf=all.filter(x=>x.topic&&briefDate(x)===(day.value||dates));
        $("brief-list").innerHTML="<p>匹配 "+hits.length+" 条 · 另列同主题观察</p>"+gulfWatch(gulf)+hits.slice(start,start+15).map(briefStory).join("");
        $("brief-prev").disabled=!start;$("brief-next").disabled=start+15>=hits.length;
      }
      $("brief-reset").onclick=()=>{day.value=kind.value=field.value="";draw(true);};
      day.onchange=kind.onchange=field.oninput=()=>draw(true);
      $("brief-prev").onclick=()=>{briefQuery.start-=15;draw(false);};
      $("brief-next").onclick=()=>{briefQuery.start+=15;draw(false);};
      draw(false);
    }
    host.onclick=e=>{
      const b=e.target.closest("button");if(!b)return;
      if(b.hasAttribute("data-open-news")){briefQuery={date:"",category:"",text:"",start:0};showNews(null);}
      if(b.hasAttribute("data-brief-review"))navigate("review");
      if(b.dataset.briefStock||b.dataset.briefSector){
        const industry=b.dataset.briefSector||null;
        deskJump={page:run?"review":industry?"market":"lookup",industry,query:industry||b.dataset.briefStock};
        navigate(deskJump.page);
      }
    };
  }catch{
    if(!req.signal.aborted){host.hidden=false;host.textContent="本机市场情报暂不可读，个股事件单独核对。";}
  }
}
