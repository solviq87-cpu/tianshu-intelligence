"use strict";
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
const chinaTime = new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",hour12:false,hour:"2-digit",minute:"2-digit",second:"2-digit"});
const clock = s => chinaTime.format(new Date(s));
const stamp = s => new Date(s).toLocaleDateString("sv-SE", {timeZone:"Asia/Shanghai"})+" "+clock(s)+(s.match(/\.\d+/)?.[0]||"");
const labels = {all:"全部证券",eligible:"入选",observe:"观察",blocked:"风险拦截",no_match:"未入选"};
const icons = {
  all:'<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  eligible:'<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
  observe:'<path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/>',
  blocked:'<path d="m12 2 8 3v7q0 6-8 10-8-4-8-10V5Z M12 8v5m0 3v.1"/>',
  no_match:'<circle cx="12" cy="12" r="9"/><path d="M8 12h8"/>',
  lines:'<path d="M4 3v18h17M9 16v-4m5 4V6m5 10V9"/>',
  down:'<path d="m6 9 6 6 6-6"/>'
};
const icon = key => '<svg viewBox="0 0 24 24" aria-hidden="true">'+icons[key]+'</svg>';
const badge = status => '<span class="badge '+status+'">'+labels[status]+'</span>';
const priceDisplay = new Intl.NumberFormat("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:6});
const price = n => priceDisplay.format(Number(n));
const readable = s => s.replace(/-?\d+\.\d{5,}(?= 分|%)/g, n => "约"+Number(n).toFixed(4));
function yuan(value){
  if(value===null)return "缺失";
  // The exact amount may differ from a rounded threshold by less than a cent.
  if(!/^\d+(?:\.\d+)?$/.test(value))return esc(value)+" 元";
  const [integer, decimals=""]=value.split(".");
  const fraction=decimals.replace(/0+$/,"");
  return integer.replace(/\B(?=(\d{3})+(?!\d))/g,",")+(fraction?"."+fraction:"")+" 元";
}
const changeClass = r => Number(r.pct)>0 ? "up" : Number(r.pct)<0 ? "down" : "";
const hits = r => r.rules.filter(x=>x.hit);
function ruleSummary(r){
  const checked=r.rules.length;
  if(!checked && r.partial_rules?.some(s=>s.independent))return "动量达标<small>组合待核</small>";
  if(!checked)return "资料不足";
  const matched=hits(r).length;
  return checked===5?matched+" / 5":matched+" 项<small>"+(5-checked)+" 项待核</small>";
}
function ruleDetails(r){
  const partial=r.partial_rules||[];
  const note=partial.length?"待核策略只列出已有依据和缺项，不计入组合。":
    r.rules.length<5?"缺少部分数据，仅展示可复算的策略。":"";
  return (note?'<p class="check muted">'+note+'</p>':"")+[...r.rules,...partial].map(s=>{
    const pending=s.known!=null;
    const amount=pending?"已核 "+s.known+" / "+s.total+" 项":s.score+" 分 · 门槛 "+s.threshold;
    const state=pending?(s.independent?"待核换手":"待核"):(s.hit?"命中":"未命中");
    return `<details><summary class="rulehead"><b>${esc(s.name)}</b>
      <span class="points">${esc(amount)}</span>
      <span class="${!pending&&s.hit?"hit":"muted"}">${state}</span>${icon("down")}</summary>
      ${pending?'<small>门槛 '+esc(s.threshold)+' 分'+(s.independent?' · 已达动量门槛，换手未核':'')+'</small>':""}
      <ul>${s.reasons.map(x=>'<li>'+esc(readable(x))+'</li>').join("")}</ul></details>`;
  }).join("");
}
const code = r => r.entity_id.replace(":stock:", " ");
const count = (run, status) => run.rows.filter(x=>status==="all" || x.status===status).length;
function selection(batch){
  const confirmed=count(batch,"eligible"), pending=count(batch,"observe");
  if(pending)return {label:"确认入选",value:confirmed||"—",note:pending+" 只证据不足，仅观察"};
  let note="";
  if(batch.rows.every(r=>r.status==="no_match" && r.rules.length===5)){
    note=batch.rows.some(r=>hits(r).length)?"有单项命中，组合均未达标":"本批五项策略均未命中";
  }
  return {label:"入选",value:confirmed,note};
}
function recordSummary(batch){
  const {label,value,note}=selection(batch);
  const verdict=value==="—"?"暂无确认入选":label+" "+value+" 只";
  return ["共 "+batch.rows.length+" 只",verdict,"拦截 "+count(batch,"blocked")+" 只",note].filter(Boolean).join(" · ");
}
const mode = r => r.mode==="synthetic"?"合成样例":r.mode==="historical"?"历史回放":r.catalog_only?"日线留档":r.expired?"历史留档":"盘后日线";
const origin = r => r.mode==="synthetic"?"合成数据":r.quote_sources?.join("、")||r.source;
const tabNames = ["策略依据", "风险审核", "行情证据", "图表", "情报"];
const attribution = proof => proof ? esc(proof.source)+(proof.known_at?" · 可知于 "+esc(stamp(proof.known_at)):"") : "原留档未记录来源";
function riskEvidence(r,name,reason){
  if(name==="市场"){
    const m=run.breadth, risk=attribution(run.market_evidence);
    if(!m)return risk;
    const coverage="全市场合格覆盖 "+m.qualified_observed+" / "+m.universe_size+" 家，"+
      (m.qualified_observed?"涨 "+m.qualified_up+"、跌 "+m.qualified_down+"、平 "+m.qualified_flat+" 家":"暂无分布");
    return risk+"<br>"+esc(coverage)+"<br>市场宽度 "+
      (m.score===null?"覆盖不足，未计分":esc(m.score)+" 分")+" · "+attribution(m)+
      "<br>源时间 "+esc(stamp(m.source_time))+" · 接收 "+esc(stamp(m.received_time));
  }
  if(name==="板块")return "个股证据 · "+attribution(r.stock_evidence);
  const proof=r.announcement_evidence;
  return attribution(proof)+(proof?.events||[]).map(event=>
    "<br>"+(reason===event.title?"":esc(event.title)+" · ")+"发布 "+esc(stamp(event.published_at))+
    " · 首次可知 "+esc(stamp(event.known_at))).join("");
}
let runs=[], run, selected, filter="all", tab=0, section="overview";
const pages={
  overview:["市场概览"],lookup:["证券搜索"],
  studyHits:["历史命中"],home:["日线选股"],market:["市场与板块"],history:["收盘留档"],
  session:["盘中发现","/api/session",renderSession],
  pools:["选股池",poolQuery,renderPools],
  events:["新闻与公告","/api/events",renderEvents],
  tracking:["关注与持仓","/api/tracking",renderTracking],
  outbox:["私密通知","/api/outbox",renderOutbox],
  review:["复盘与次日计划","/api/reviews",renderReview],
  research:["历史研究／当前复算","/api/history-research",renderHistoryResearch],
  learning:["学习日报","/api/studies",renderStudies],
  shadows:["候选与审批","/api/shadows",renderShadows],
};
let workspaceRequest, workspaceTimer, historyRequest;
const fullPages=new Set(["history","lookup","events","tracking","outbox","learning"]);
const needsHistory=()=>!!priorPage&&priorPage.section!=="review"||fullPages.has(section);
function navigate(key,prior=null){
  if(!Object.hasOwn(pages,key))return;
  if(section==="research"&&key!=="research")studyPosition={};
  section=key;priorPage=prior;
  if(!prior&&fullPages.has(key)&&runs.some(r=>r.catalog_only)){
    preparing("正在核对历史批次…");
    // One catalogue expansion serves all pages that need the same archive.
    if(!historyRequest)load(true,null,true);
  }else{
    if(historyRequest){
      historyRequest.abort();
      historyRequest=null;
      $("reload").disabled=false;
    }
    render();
  }
  window.scrollTo(0,0);
  if(section==="lookup")$("query")?.focus({preventScroll:true});
}
const conserve=()=>navigator.connection?.saveData||["2g","slow-2g"].includes(navigator.connection?.effectiveType);
async function workspacePage(url,display,refresh=false,saved=null){
  const area=$("workspace-view"), request=new AbortController();
  workspaceRequest?.abort();
  workspaceRequest=request;
  clearTimeout(workspaceTimer);
  if(!refresh){
    workspaceTimer=null;
    area.replaceChildren();
    area.onclick=null;
    $("caption").textContent="正在读取本机留档…";
  }
  try{
    const started=Date.now(), sessionStart=url==="/api/session"?sessionRequestClock():null;
    let data;
    if(url==="/api/history-research"&&studyPosition.localCode){
      const res=await apiFetch(url+"?code="+encodeURIComponent(studyPosition.localCode),{signal:request.signal,cache:"no-store"});
      if(!res.ok)throw Error();
      data=await res.json();
      if(request.signal.aborted)return;
      if(receiptData&&data.generation&&data.generation!==(await receiptData)?.generation){
        area.textContent="日线版本已更新，请刷新页面后重新打开。";return;
      }
      studyPosition={...studyPosition,batch:data.batch,entity:data.rows[0].entity,window:0,query:""};
    }else if(url==="/api/history-research")data=await readHistorySample();
    else{
      const target=url==="/api/reviews"?url+"?batch="+encodeURIComponent(reviewSelection||"null"):url;
      const res=await apiFetch(target,{signal:request.signal,cache:"no-store"});
      if(!res.ok)throw Error();
      data=await res.json();
    }
    if(request.signal.aborted)return;
    const due=started+data?.refresh_after_ms;
    if(url==="/api/tracking"&&due<=Date.now()){
      // The reply already missed its local expiry. Never paint the older risk or valuation.
      area.replaceChildren();
      workspaceTimer=setTimeout(()=>workspacePage(url,display),1);
      return;
    }
    const interval=await (sessionStart?display(area,data,sessionStart):display(area,data));
    if(request.signal.aborted)return;
    restoreScroll(saved);
    workspaceTimer=null;
    // Do not stretch a server deadline in data saver mode. The daily timer
    // already reloads this view if it is due first.
    if((url==="/api/outbox"||url==="/api/session"||url==="/api/tracking") && Number.isFinite(due) && due<nextRead){
      const slow=conserve()&&(url==="/api/tracking"||url==="/api/session"&&!data.formal);
      const delay=Math.min(interval>0?interval*(slow?3:1):2147483647,Math.max(1,due-Date.now()));
      workspaceTimer=setTimeout(()=>workspacePage(url,display,url!=="/api/tracking"||Date.now()<due),delay);
    }else if(interval>0)workspaceTimer=setTimeout(()=>workspacePage(url,display,true),conserve()?interval*3:interval);
  }catch{
    if(request.signal.aborted)return;
    workspaceTimer=null;
    if(url==="/api/session"&&accessState?.heads)accessState.heads.tape=null;
    if(url==="/api/outbox"&&accessState?.heads)accessState.heads.notice=null;
    if(url==="/api/tracking"&&accessState?.heads)accessState.heads.tracking=null;
    if(url==="/api/shadows"&&accessState?.heads)accessState.heads.shadow=null;
    if(url==="/api/studies"&&accessState?.heads)accessState.heads.study=null;
    $("mode").textContent="";
    area.replaceChildren();
    $("caption").textContent="读取失败，请检查本机服务和留档后重试。";
  }
}
function reset(){
  listLimit=80;selected=null; tab=0; filter="all"; $("search").value="";
}
function render(saved=null){
  clearChart();
  workspaceRequest?.abort();
  clearTimeout(workspaceTimer);workspaceTimer=null;
  const [title,url,display]=pages[section];
  const showingMarket=section==="market", archiving=section==="history";
  $("market-view").hidden=!showingMarket || !run;
  syncNavigation();
  $("title").textContent=title;
  $("screen").hidden=section!=="home" || !run;
  $("archives").hidden=!archiving || !run;
  const area=$("workspace-view");
  area.hidden=!url&&section!=="overview"&&section!=="lookup";
  area.onclick=null;
  area.replaceChildren();
  marketBrief(section);
  historyPanel(section);
  receiptPanel(section);
  if(section==="studyHits"){
    $("batch").parentElement.hidden=true;
    $("mode").textContent="仅研究";
    $("caption").textContent="历史研究／当前复算 · 与正式批次分列";
    return;
  }
  const bound=typeof url==="function";
  $("batch").parentElement.hidden=!!priorPage || (!bound && !!url) || archiving || !run;
  $("mode").textContent=run && !archiving && (!url || bound) ? mode(run) : "";
  if(url && !bound){workspacePage(url,display,false,saved);return;}
  if(!run){
    $("caption").textContent="尚无正式收盘判定批次。历史研究单列，不计入正式选股。";
    if(section==="overview")renderOverview(area,run);
    if(section==="lookup")renderLookup(area,saved);
    return;
  }
  if(archiving){
    $("caption").textContent="按判定时间倒序排列，保留原始价格、策略依据和风险结论。";
    $("archives").innerHTML='<div class="toolbar"><h2>已保存批次</h2><span class="muted">共 '+runs.length+' 批</span></div>'+
      runs.map((r,i)=>`<button class="record" data-run="${i}">
        <strong>${esc(r.trade_date)}</strong><span>${mode(r)}</span>
        <span>${recordSummary(r)}</span>
        <span class="muted">${esc(origin(r))} · 判定于 ${clock(r.as_of)}</span><span class="open">查看留档 →</span></button>`).join("");
    return;
  }
  const result=selection(run);
  $("caption").textContent="判定于 "+clock(run.as_of)+"（北京） · "+(run.mode==="synthetic"?
    "虚构证券与行情，非实时":origin(run)+" · 仅显示本批次覆盖范围")+(result.note?" · "+result.note:"");
  $("batch").value=String(runs.indexOf(run));
  if(bound){workspacePage(url(run),display,false,saved);return;}
  if(showingMarket){renderMarket(run);restoreScroll(saved);return;}
  if(section==="overview"){renderOverview(area,run);restoreScroll(saved);return;}
  if(section==="lookup"){renderLookup(area,saved);return;}
  if(priorPage&&selected){
    $("title").textContent="个股详情";
    $("caption").textContent=stamp(run.as_of)+" · "+origin(run)+" · 原批次";
    renderDetails();return;
  }
  renderNewsSummary(run);
  $("summary").innerHTML=Object.entries(labels).map(([key,label])=>
    `<button class="metric ${key} ${filter===key?'active':''}" aria-pressed="${filter===key}" data-filter="${key}">
    <i>${icon(key)}</i><span>${key==="eligible"?result.label:label}<strong>${key==="eligible"?result.value:count(run,key)}</strong></span></button>`).join("");
  renderList();
}
function renderList(){
  const search=$("search").value.toLowerCase().trim();
  const indices=new Map(run.rows.map((r,i)=>[r,i]));
  const rows=run.rows.filter(r=>(filter==="all"||filter===r.status)&&localSearch(r,search));
  if(!rows.includes(selected)) {selected=rows[0];tab=0;}
  const visible=rows.slice(0,listLimit);
  $("list").innerHTML='<div class="row columns"><span>证券</span><span>所属板块</span><span>收盘价</span><span>涨跌幅</span><span>单项命中</span><span>结果</span></div>'+
    (rows.length?visible.map(r=>`<button class="row ${r===selected?"selected":""}" aria-pressed="${r===selected}" data-stock="${indices.get(r)}">
      <span><strong>${esc(r.name)}</strong><small>${esc(code(r))}</small></span>
      <span>${esc(r.sector)}</span><span class="num">${price(r.price)}</span>
      <span class="num ${changeClass(r)}">${esc(r.pct)}%</span>
      <span>${ruleSummary(r)}</span>${badge(r.status)}</button>`).join(""):
      '<p class="empty">'+(search?"没有符合搜索条件的证券":filter==="eligible"&&count(run,"observe")?"暂无确认入选，仍有证券资料不足":"本批次没有此类结果")+'</p>');
  $("foot").innerHTML=`<span>显示 ${visible.length} / ${rows.length} 只</span>${rows.length>listLimit?'<button class="text-link" id="more-stocks">显示更多 ↓</button>':"<span>收盘价为判定时价格</span>"}`;
  renderDetails();
}
function renderDetails(){
  clearChart();
  workspaceRequest?.abort();
  const r=selected;
  if(!r){$("details").innerHTML='<p class="empty">选择证券查看判定依据</p>';return;}
  const amount=yuan(r.amount);
  const turnover=r.turnover===null?"缺失":esc(r.turnover)+"%";
  $("details").innerHTML=`
    <div class="detailtop"><h2>${icon("lines")}判定详情</h2>${badge(r.status)}</div>
    <div class="detailbody"><div class="stock"><div><div class="identity"><strong>${esc(r.name)}</strong><small>${esc(code(r))}</small></div>
    <small>${esc(r.sector)}</small></div>
    <div class="price"><b>${price(r.price)}</b><span class="${changeClass(r)}">${esc(r.pct)}%</span></div></div>
    <div class="numbers"><div><small>参考前收</small><b>${price(r.prior)}</b></div><div><small>换手率</small><b>${turnover}</b></div><div><small>成交额</small><b>${amount}</b></div></div>
    <details id="later-quotes" class="check"><summary class="section-head">${(r.original_status||r.status)==="eligible"?
      "入选价 "+price(r.price)+" 元 · 查看后续变化":"查看后续报价"} ${icon("down")}</summary>
      <div id="price-progress" role="status"></div></details>
    ${ongoingRisk(r)}<div class="verdict ${r.original_status||r.status}">${r.original_status?"原判 · "+labels[r.original_status]+"　":""}${esc(r.reasons.map(readable).join("；"))}</div>
    ${r.sector_warnings?.length?`<div class="verdict observe">板块风险待复核 · ${esc(r.sector_warnings.join(" · "))}。不自动派发机会。</div>`:""}
    ${r.session_warning?`<div class="verdict observe">${esc(r.session_warning)}。不自动派发机会。</div>`:""}
    <div class="tabbar">${tabNames.map((name,i)=>`<button class="${tab===i?"active":""}" data-tab="${i}" aria-pressed="${tab===i}">${name}</button>`).join("")}</div>
    <div id="evidence"></div>
    <div class="tail"><span>行情时点 ${clock(r.source_time)}</span><span>私密通知 · ${esc(r.notification)}${r.delivery_state?" · 此前"+esc(r.delivery_state):""}</span></div>
    <button class="back" id="back">↑ 返回证券清单</button></div>`;
  $("back").onclick=()=>$("stocks").scrollIntoView();
  wireLaterPrices(run,r);
  if(tab===0){
    $("evidence").innerHTML='<div class="check muted">个股因子 · '+attribution(r.stock_evidence)+
      '<br>市场分项 · '+attribution(run.market_evidence)+'</div>'+ruleDetails(r);
  } else if(tab===1){
    $("evidence").innerHTML=r.risk.map(([name,state,reason])=>
      `<div class="check"><b>${esc(name)}</b><span class="badge ${state==="block"?"blocked":state==="clear"?"eligible":"observe"}">${state==="block"?"拦截":state==="clear"?"通过":"资料不足"}</span><p>${esc(reason)}</p><small>${riskEvidence(r,name,reason)}</small></div>`).join("");
  } else if(tab===4){
    renderStockNews(r);
  } else if(tab===3){
    renderChart(run,r);
  } else {
    const values={"数据用途":mode(run),"行情来源":r.quote_source??origin(run),"交易日期":run.trade_date,"报价时间":stamp(r.source_time),"接收时间":stamp(r.received_time),"判定时间":stamp(run.as_of),
      ...(run.benchmark_source?{"核价来源":r.benchmark_clock?.source??run.benchmark_source,"核价源时间":stamp(r.benchmark_clock?.source_time??run.benchmark_time)}:{}),
      ...(run.benchmark_received?{"核价接收":stamp(r.benchmark_clock?.received_time??run.benchmark_received),"整批核价可知":stamp(run.benchmark_known)}:{}),
      ...(run.verified_at?{"核验时间":stamp(run.verified_at)}:{}),
      "价格口径":"人民币元 · 不复权","原规则版本":run.version,"通知状态":r.notification};
    for(const [field,label] of [["total_cap_cny","总市值"],["float_cap_cny","流通市值"]])
      values[label]=moneyShort(r.bar?.[field]??r.measurements?.[field]?.value);
    const volume=r.derived?.volume_ratio;
    if(volume){
      values["收盘量比"]=Number(volume.value).toLocaleString("zh-CN",{maximumSignificantDigits:6})+" 倍";
      values["量比依据"]=volume.first_date+" 至 "+run.trade_date+"，当日成交股数 ÷ 前五个交易日日均股数";
    }
    for(const [field,label,unit] of [["turnover_pct","换手率","%"],["volume_ratio","量比"," 倍"],
      ["main_inflow_cny","主力净流入"," 元"],["float_cap_cny","流通市值"," 元"],["total_cap_cny","总市值"," 元"]]){
      const m=r.measurements?.[field];
      if(!m)continue;
      values[label+"来源"]=m.source+" · "+m.value+unit;
      values[label+"源时间"]=stamp(m.source_time);
      values[label+"接收"]=stamp(m.received_time);
    }
    $("evidence").innerHTML="<dl>"+Object.entries(values).map(([k,v])=>`<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")+"</dl>";
  }
}
function preparing(message){
  clearChart();
  workspaceRequest?.abort();
  clearTimeout(workspaceTimer);workspaceTimer=null;
  syncNavigation();
  $("title").textContent=pages[section][0];
  $("receipt-panel").hidden=$("history-panel").hidden=true;
  $("screen").hidden=$("archives").hidden=$("market-view").hidden=$("workspace-view").hidden=true;
  $("caption").textContent=message;
}
let pinned=false;
function openRun(i){
  const batch=runs[i];
  if(!batch)return;
  pinned=i!==0;
  if(batch.catalog_only||($("reload").disabled&&batch.batch_ref)){
    preparing("正在核对所选批次…");
    load(false,batch.batch_ref);
    return;
  }
  run=batch;reset();navigate(section==="history"?"home":section);
}
$("batch").onchange=e=>openRun(Number(e.target.value));
for(const key of Object.keys(pages))$(key).onclick=()=>navigate(key);
for(const b of document.querySelectorAll("[data-route]"))b.onclick=()=>navigate(b.dataset.route);
$("return-page").onclick=restorePage;
$("foot").onclick=e=>{if(e.target.id==="more-stocks"){listLimit+=80;renderList();}};
$("archives").onclick=e=>{const b=e.target.closest("[data-run]");if(b)openRun(Number(b.dataset.run));};
$("summary").onclick=e=>{
  const b=e.target.closest("[data-filter]");
  if(b){listLimit=80;filter=b.dataset.filter;tab=0;selected=null;render();}
};
$("search").oninput=()=>{listLimit=80;renderList();};
$("list").onclick=e=>{
  const b=e.target.closest("[data-stock]");
  if(!b)return;
  pinned=true;
  selected=run.rows[Number(b.dataset.stock)];tab=selected.status==="blocked"?1:0;
  renderList();
  if(matchMedia("(max-width:850px)").matches)$("details").scrollIntoView();
};
$("details").onclick=e=>{
  const b=e.target.closest("[data-tab]");
  if(chartRequest&&b&&Number(b.dataset.tab)===tab)return;
  if(b){pinned=true;tab=Number(b.dataset.tab);renderDetails();}
};
let expiryTimer, loadRequest, nextRead=Infinity;
function inspectingBatch(){
  return !!run&&(pinned||!!priorPage||section==="lookup"||
    section==="home"&&(filter!=="all"||$("search").value!==""||!!$("details").querySelector("details[open]")));
}
function followArchive(heads,resume=null){
  // Use the existing paired heartbeat. A new quote does not invalidate
  // daily history, and an active intraday view already has its own clock.
  if(!heads||(!resume&&$("reload").disabled))return;
  const previous=accessState.heads;
  const keep=inspectingBatch();
  const next=heads.close!==((keep?runs[0]:run)?.batch_ref??null);
  // A terminal-side approval, receipt or revocation can change both the
  // notification page and an already open stock, without a new quote.
  if(next||heads.event!==previous?.event||heads.notice!==previous?.notice){
    load(!next||keep,null,false,heads);
    return;
  }
  if(resume&&resume.section===section){
    render(resume);
    accessState.heads=heads;
    return;
  }
  if((heads.study!==previous?.study && ["learning","outbox"].includes(section)) ||
     (heads.shadow!==previous?.shadow && section==="shadows")){
    const [,url,display]=pages[section];
    workspacePage(url,display,true);
  }
  const changed=heads.tape!==previous?.tape;
  if(section==="home")refreshLaterPrices?.(changed);
  if(section==="overview"&&(changed||recheckPulse))summarizeSession(run);
  if(changed&&section==="outbox")workspacePage("/api/outbox",renderOutbox,true);
  if(changed&&!workspaceTimer){
    if(section==="session")workspacePage("/api/session",renderSession,true);
    if(section==="lookup"&&lookupScope==="session")render(rememberPage());
  }
  // A watch or position revision can arrive while there is no active tape.
  if(section==="tracking"&&(heads.tracking!==previous?.tracking||changed&&!workspaceTimer))
    workspacePage("/api/tracking",renderTracking,true);
  accessState.heads=heads;
}
async function load(keepSelection=false,reference=null,expandHistory=false,heads=null,reviewLink=null){
  const atSection=section;
  const request=new AbortController();
  loadRequest?.abort();
  loadRequest=request;
  historyRequest=expandHistory?request:null;
  // Keep the active decision's deadline while an optional history read
  // is pending. Leaving that page must not cancel or extend the deadline.
  if(!expandHistory&&!heads){
    clearTimeout(expiryTimer);
    nextRead=Infinity;
  }
  const started=Date.now(), readStart=performance.now();
  $("reload").disabled=true;
  try{
    const focus=reference||(keepSelection&&run?.batch_ref)||"latest";
    const url=needsHistory()?"/api/runs":"/api/runs?focus="+encodeURIComponent(focus);
    const res=await apiFetch(url,{cache:"no-store",signal:request.signal});
    if(!res.ok)throw Error();
    const received=await res.json(), receivedAt=performance.now();
    if(request.signal.aborted)return;
    if(heads&&(exiting||document.hidden||atSection!==section||(!keepSelection&&inspectingBatch())))return;
    if(fullPages.has(section)&&received.some(r=>r.catalog_only))return load(true);
    const saved=heads&&keepSelection?rememberPage():null;
    if(saved?.news)newsFilter=saved.news.filter;
    if(heads)accessState.heads=heads;
    clearTimeout(expiryTimer);
    nextRead=Infinity;
    runs=received;
    keepSelection=!reference&&(keepSelection||!!priorPage||section==="lookup");
    const next=runs.find(r=>run && !r.catalog_only && r.batch_id===run.batch_id && r.trade_date===run.trade_date && r.mode===run.mode);
    // Manual reload opens the latest decision. A deadline refresh keeps
    // the batch being inspected without changing the selected security.
    const reading=keepSelection&&section==="home"&&$("later-quotes")?.open?selected:null;
    run=keepSelection && next ? next : runs.find(r=>!r.catalog_only);
    $("batch").replaceChildren(...runs.map((r,i)=>new Option(r.trade_date+" · "+mode(r)+(runs.length>1?" "+clock(r.as_of):""),i)));
    if(keepSelection && next){
      selected=next.rows.find(r=>selected && r.signal_id===selected.signal_id);
    }else{priorPage=null;reset();}
    if(reviewLink&&section==="review"&&reviewLink.button.isConnected&&run?.batch_ref===reference){
      const item=run.rows.find(t=>t.signal_id===reviewLink.signal&&t.entity_id===reviewLink.entity);
      if(item)openStock(run,item,reviewLink.tab);
      else $("review-count").textContent="未定位到同批原判，请核对留档。";
    }else render(saved);
    if(reading&&selected?.signal_id===reading.signal_id&&selected.snapshot_id===reading.snapshot_id)
      $("later-quotes").open=true;
    if(section==="lookup")$("query")?.focus({preventScroll:true});
    noteReading(readStart,receivedAt,request,section==="overview");
    // Re-read the archive once at the nearest server deadline. No client
    // eligibility calculation, market polling or notification dispatch.
    for(const r of runs){
      if(Number.isFinite(r.refresh_after_ms))nextRead=Math.min(nextRead,started+r.refresh_after_ms);
    }
    if(Number.isFinite(nextRead))expiryTimer=setTimeout(()=>load(true),Math.max(1,nextRead-Date.now()));
  }catch{
    if(request.signal.aborted||(heads&&(exiting||atSection!==section)))return;
    runs=[];run=null;priorPage=null;render();
    $("caption").textContent="收盘记录读取失败，请检查工作台服务或本地留档后重试。";
  }finally{
    if(historyRequest===request)historyRequest=null;
    if(!request.signal.aborted)$("reload").disabled=false;
  }
}
document.addEventListener("visibilitychange",()=>{
  if(!document.hidden && Date.now()>=nextRead)load(true);
});
$("reload").onclick=()=>{pinned=false;
  if($("receipt-list")?.isConnected)$("receipt-list").saveSelection?.();
  historySample=receiptData=null;load();};
startAccess();
