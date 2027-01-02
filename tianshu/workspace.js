"use strict";
// Only the layout changes on small screens. Identity, evidence and state all come
// from the same archived run, including when the search crosses trading dates.
let lookupText="", lookupScope="current", lookupLimit=60, listLimit=80, priorPage=null;
function rememberPage(){
  return {section,batch:run&&[run.mode,run.trade_date,run.batch_id],y:window.scrollY,
    tape:section==="session"||section==="lookup"&&lookupScope==="session"?
      {scope:$("workspace-view").dataset.scopeRef,keys:[...document.querySelectorAll("#workspace-view [data-entity][open]")].map(e=>e.dataset.entity)}:null,
    expanded:[...document.querySelectorAll("#market-view .sector-panel details, #workspace-view details")].map(d=>d.open),
    news:section==="events"?{filter:currentNewsFilter,kind:$("news-kind")?.querySelector("[aria-pressed=true]")?.dataset.kind,
      search:$("news-search")?.value}:null};
}
function restorePage(){
  const saved=priorPage;
  if(!saved)return;
  const batch=runs.find(r=>saved.batch?.every((value,i)=>value===[r.mode,r.trade_date,r.batch_id][i]));
  if(batch)run=batch;
  if(saved.news)newsFilter=saved.news.filter;
  priorPage=null;
  section=saved.section;
  reset();render(saved);
}
function restoreScroll(saved){
  if(!saved||section!==saved.section)return;
  if(saved.news&&$("news-search")){
    $("news-search").value=saved.news.search||"";
    $("news-kind").querySelector('[data-kind="'+saved.news.kind+'"]')?.click();
  }
  document.querySelectorAll("#market-view .sector-panel details, #workspace-view details").forEach((d,i)=>{
    if(saved.tape)d.open=$("workspace-view").dataset.scopeRef===saved.tape.scope&&saved.tape.keys.includes(d.dataset.entity);
    else if(saved.expanded[i]!=null)d.open=saved.expanded[i];
  });
  window.scrollTo(0,saved.y);
}
function syncNavigation(){
  const group={market:"overview",session:"overview",events:"overview",pools:"home",studyHits:"home",outbox:"tracking",history:"review",research:"review",learning:"review",shadows:"review"}[section]||section;
  for(const el of document.querySelectorAll("#main-nav button,#sections button,#outbox")){
    const active=(el.dataset.route||el.id)===(el.closest("#main-nav")?group:section);
    el.classList.toggle("active",active);
    if(active)el.setAttribute("aria-current","page");else el.removeAttribute("aria-current");
  }
  for(const el of document.querySelectorAll("#sections [data-group]"))el.hidden=el.dataset.group!==group;
  const direct=!!priorPage&&section==="home";
  $("screen").classList.toggle("direct",direct);
  $("return-page").hidden=!direct;
  if(direct)$("return-page").textContent="← 返回"+pages[priorPage.section][0];
}
function localSearch(r,q){
  if(!q)return true;
  const symbol=code(r);
  const quote=q.match(/^(\d{6})\.(sh|sz|bj)$/);
  if(quote)return symbol===quote[2].toUpperCase()+" "+quote[1];
  return [r.name,symbol,symbol.replaceAll(" ",""),r.sector].some(t=>t.toLowerCase().includes(q));
}
function signed(value){
  return `<b class="${changeClass({pct:value})}">${Number(value)>0&&!String(value).startsWith("+")?"+":""}${esc(value)}%</b>`;
}
function renderLookup(area,saved){
  if(!run)lookupScope="session";
  let tape=null, issue="正在读取本机盘中观测…", daily=new Map();
  area.innerHTML=`<section class="panel lookup">
    <div class="lookup-tools">
    <label class="search"><svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
    <input type="search" id="query" placeholder="输入证券名称、代码或板块" autocomplete="off" aria-label="搜索留档" enterkeyhint="search"></label>
    <div class="periods"><button data-scope="current">当前批次</button><button data-scope="archive">全部留档</button><button data-scope="session">盘中观测</button></div>
    </div><div class="lookup-count muted" id="lookup-count" role="status"></div><div id="matches"></div></section>`;
  const field=$("query");
  field.value=lookupText;
  function match(){
    const q=lookupText.toLowerCase().trim(), rows=[];
    for(const b of area.querySelectorAll("[data-scope]")){
      b.disabled=!run&&b.dataset.scope!=="session";
      b.setAttribute("aria-pressed",b.dataset.scope===lookupScope);
    }
    const box=$("matches");
    box.onclick=null;
    box.classList.toggle("data-panel",lookupScope==="session");
    if(lookupScope==="session"){
      $("batch").parentElement.hidden=true;
      $("mode").textContent=tape?sessionMode(tape):"";
      $("caption").textContent=tape?stamp(tape.as_of)+" · "+tape.phase+" · 按回车展开首条":"仅查询本机盘中记录";
      if(!tape){
        $("lookup-count").textContent=issue;
        box.replaceChildren();
        return;
      }
      const results=tape.rows.filter(r=>localSearch(r,q));
      const open=new Set(tape.session_scope===area.dataset.scopeRef?
        [...box.querySelectorAll("details[open]")].map(d=>d.dataset.entity):[]);
      area.dataset.scopeRef=tape.session_scope;
      $("lookup-count").textContent="核对于 "+clock(tape.checked_at)+" · 本批 "+results.length+" 条匹配记录";
      box.innerHTML=results.length?sessionRows(results.slice(0,lookupLimit),open,daily):
        '<p class="empty">本次观测中没有匹配证券。</p>';
      if(results.length>lookupLimit){
        const more=document.createElement("button");
        more.className="expand-results";more.textContent="显示更多记录 ↓";
        more.onclick=()=>{lookupLimit+=60;match();};
        box.append(more);
      }
      wireSessionDaily(box,daily);
      return;
    }
    const lookupArchive=lookupScope==="archive";
    const dates=lookupArchive?runs:[run];
    for(const batch of dates){
      for(const row of batch.rows)if(localSearch(row,q))rows.push({batch,row});
    }
    $("batch").parentElement.hidden=lookupArchive;
    $("mode").textContent=lookupArchive?"逐批回看":mode(run);
    $("caption").textContent=lookupArchive?"按判定时间倒序，每条结果只打开当时的留档。":"仅搜索选中批次，按回车打开首条判定。";
    $("lookup-count").textContent=dates.length+" 个批次 · "+rows.length+" 条匹配记录";
    $("matches").innerHTML=rows.length?rows.slice(0,lookupLimit).map(({batch,row:r},i)=>
      `<button class="match" data-match="${i}"><span><b>${esc(r.name)}</b><small>${esc(code(r))} · ${esc(r.sector)}</small></span>
      <span>${esc(batch.trade_date)}<small>${mode(batch)} · ${clock(batch.as_of)}</small></span>
      <span>${price(r.price)}<small>${signed(r.pct)}</small></span>${badge(r.status)}<span class="more">查看 →</span></button>`
    ).join("")+(rows.length>lookupLimit?'<button class="expand-results" id="more-matches">显示更多记录 ↓</button>':""):
      '<p class="empty">没有匹配记录，请检查名称、代码或扩大查询范围。</p>';
    $("matches").onclick=e=>{
      if(e.target.id==="more-matches"){lookupLimit+=60;match();return;}
      const el=e.target.closest("[data-match]");
      if(el){const {batch,row}=rows[Number(el.dataset.match)];openStock(batch,row,row.status==="blocked"?1:0);}
    };
  }
  async function refreshTape(){
    const request=new AbortController();
    workspaceRequest=request;
    try{
      const elapsed=sessionRequestClock();
      const res=await apiFetch("/api/session",{signal:request.signal,cache:"no-store"});
      if(!res.ok)throw Error();
      const next=await res.json();
      if(request.signal.aborted||!field.isConnected)return;
      tape=next&&!next.unavailable?next:null;
      watchSessionExpiry(tape,elapsed,()=>{
        if(tape===next&&field.isConnected&&lookupScope==="session")match();
      });
      issue=next?.unavailable||"尚无盘中留档，无法核对当前报价。";
      daily=tape?sessionDaily(tape):new Map();
      match();restoreScroll(saved);saved=null;
      workspaceTimer=tape?.mode==="intraday"?setTimeout(refreshTape,Math.min(conserve()?15000:5000,Math.max(1,(tape.refresh_after_ms??Infinity)-elapsed()))):null;
    }catch{
      if(request.signal.aborted||!field.isConnected)return;
      workspaceTimer=null;
      if(accessState?.heads)accessState.heads.tape=null;
      tape=null;issue="读取失败，请检查本机服务和留档后刷新。";match();
    }
  }
  for(const b of area.querySelectorAll("[data-scope]"))b.onclick=()=>{
    if(lookupScope===b.dataset.scope)return;
    workspaceRequest?.abort();clearTimeout(workspaceTimer);workspaceTimer=null;
    lookupScope=b.dataset.scope;lookupLimit=60;tape=null;saved=null;
    issue="正在读取本机盘中观测…";match();
    if(lookupScope==="session")refreshTape();
  };
  field.oninput=()=>{lookupText=field.value;lookupLimit=60;match();};
  field.onkeydown=e=>{if(e.key==="Enter"&&!e.isComposing)$("matches").querySelector("[data-match],summary.session-row")?.click();};
  match();
  if(lookupScope==="session")refreshTape();else restoreScroll(saved);
}
function distribution(m,v,style="spread"){
  const [up,flat,down,n]=m?[m.qualified_up,m.qualified_flat,m.qualified_down,m.qualified_observed]:[v.up,v.flat,v.down,v.count];
  if(!n)return '<p>合格覆盖不足，暂无分布</p>';
  return `<div class="${style}"><b class="up">↑ 上涨 ${up}</b><span>平盘 ${flat}</span><b class="down">↓ 下跌 ${down}</b></div>
    ${balance(up,flat,down,n)}`;
}
let recheckPulse=false;
async function summarizeSession(batch){
  workspaceRequest?.abort();
  const node=$("pulse"), request=new AbortController();
  workspaceRequest=request;
  recheckPulse=false;
  const visible=()=>{
    if(request.signal.aborted||batch!==run||!node?.isConnected||exiting)return false;
    if(document.hidden&&accessState?.state==="paired"){recheckPulse=true;return false;}
    return true;
  };
  if(!visible())return;
  try{
    const elapsed=sessionRequestClock();
    const res=await apiFetch("/api/session",{signal:request.signal,cache:"no-store"});
    if(!res.ok)throw Error();
    const data=await res.json();
    if(!visible())return;
    node.deskTape=data;
    if(batch)deskClock($("receipt-clock"),data);
    if($("receipt-clock"))paintDeskTape($("receipt-clock"),data);
    if(!data||data.unavailable){node.textContent=data?.unavailable||"等待盘中观测，尚无法核对异动。";return;}
    if(node.sessionExpiry!=null)clearTimeout(node.sessionExpiry);
    watchSessionExpiry(data,elapsed,()=>{
      if(!visible()||node.deskTape!==data)return;
      if($("receipt-clock"))paintDeskTape($("receipt-clock"),data);
      node.textContent="已到复核时限，请查看盘中发现。";
    },node);
    const separate=batch&&!sameSession(batch,data);
    const c=data.coverage;
    const moves=data.rows.filter(r=>r.events.some(e=>e.kind==="move"&&e.active));
    // Only the server can confirm which quotes and events are still valid.
    const live=data.mode==="intraday";
    recheckPulse=live&&(c.available>0||data.rows.some(r=>r.events.some(e=>e.active)));
    node.innerHTML=`<p>${sessionMode(data)} · ${esc(stamp(data.as_of))} · ${esc(data.phase)} · ${data.formal?"核对时有有效信号":"核对时暂无有效信号"}${live?" · 核对于 "+esc(clock(data.checked_at)):""}</p>
      ${separate?"<p>与所选日线不同批，单独核对。</p>":""}
      <p>可见报价 ${c.available} / ${c.total}　重点 ${c.focus}　${moves.length?"有异动原件 "+moves.length+" 只":"暂无有效异动原件"}</p>
      ${(data.screens||[]).map(s=>`<p>${screenLabel(s)}</p>`).join("")}
      ${moves.slice(0,3).map(r=>`<b>${esc(r.name)} </b>`).join("")}`;
  }catch{
    if(!visible())return;
    if(accessState?.heads)accessState.heads.tape=null;
    node.textContent="盘中留档暂时不可读，请检查本机服务。";
  }
}
function renderOverview(area,batch){
  const link=(key,text)=>`<button class="text-link" data-jump="${key}">${text} →</button>`;
  const heading=(name,key,more)=>`<div class="section-head"><h2>${name}</h2>${link(key,more)}</div>`;
  const pulse=`<section class="panel desk">${heading("盘中发现","session","查看轨迹")}${batch?'<div id="receipt-clock"></div>':""}<div id="pulse" class="muted">读取本机观测…</div></section>`;
  if(!batch){
    area.innerHTML=pulse;
    area.querySelector("[data-jump]").onclick=()=>navigate("session");
    summarizeSession(batch);return;
  }
  const v=batch.market_view, m=batch.breadth, indexes=batch.context?.indexes||[];
  const proof=batch.rows[0].risk.find(([name])=>name==="市场");
  const risk=proof?`<span class="badge ${proof[1]==="block"?"blocked":proof[1]==="clear"?"eligible":"observe"}">市场风险 · ${proof[1]==="block"?"拦截":proof[1]==="clear"?"通过":"待核"}</span> ${esc(proof[2])}`:"本批市场风险证据未记录";
  const picks=batch.rows.filter(r=>r.status==="eligible");
  const events=batch.rows.flatMap((r,i)=>(r.latest_events||[]).filter(e=>e.current&&(e.hold||e.importance==="major")).map(e=>({e,i})));
  events.sort((a,b)=>Date.parse(b.e.known_at)-Date.parse(a.e.known_at));
  const totals={eligible:selection(batch).value,observe:v.observed,blocked:v.blocked,no_match:count(batch,"no_match")};
  area.innerHTML=`<div class="dashboard">
    <section class="panel desk summary-desk">${heading(m?"市场宽度":"本批涨跌分布","market","市场详情")}
    <div class="indices">${indexes.length?indexes.map(i=>`<div><small>${esc(i.name)}</small><strong>${price(i.close)}</strong>${signed(i.pct)}</div>`).join(""):
      `<div><small>本批等权涨跌</small><strong>${signed(v.mean_pct)}</strong></div><div><small>成交额 · 已知 ${v.amount_count} / ${v.count} 只</small><strong>${esc(moneyShort(v.amount))}</strong></div>`}</div>
    <div id="close-mood" class="receipts"></div>${distribution(m,v)}<small>${m?"合格覆盖 "+m.qualified_observed+" / "+m.universe_size+" 家 · "+(m.score===null?"未计分":esc(m.score)+" 分"):
    "覆盖本批 "+v.count+" 只 · 未提供全市场分母"}${indexes.length?"":" · 指数缺证"}</small>
    <div class="desk-risk">${risk}</div></section>
    <section class="panel desk daily-desk">${heading("日线判定","pools","选股池")}
      <div class="desk-counts">${Object.entries(totals).map(([s,n])=>`<button data-result="${s}" class="${s}"><small>${labels[s]}</small><strong>${n}</strong></button>`).join("")}</div>
      <div class="section-head"><h3>本批入选</h3>${link("home","证券清单")}</div>
      ${picks.slice(0,3).map(r=>`<button class="pick" data-pick="${batch.rows.indexOf(r)}"><span><b>${esc(r.name)}</b><small>${esc(code(r))} · ${esc(r.sector)}</small></span><span>${price(r.price)}</span>${signed(r.pct)}<span class="more">依据 →</span></button>`).join("")||
      `<p class="muted">${esc(selection(batch).note||"本批没有入选记录，可在证券清单核对逐项原因。")}</p>`}
    </section>
    <section class="panel desk">${heading("板块表现","market","全部板块")}
    <p class="muted">按本批成分平均涨跌排列 · 仅展示前五个板块</p>
    ${v.sectors.slice(0,5).map((g,i)=>`<button class="sector-tip" data-sector="${i}"><b>${esc(g.name)}</b><small>${g.count} / ${g.size??"分母未知"}</small>
      ${balance(g.up,g.flat,g.down,g.count)}${signed(g.mean_pct)}</button>`).join("")}</section>
    <div class="desk-side">${pulse}<section class="panel desk">${heading("重要情报","events","新闻公告")}
    ${events.slice(0,3).map(({e,i})=>`<button class="notice-tip" data-notice="${i}"><small>${esc(stamp(e.known_at))} · ${eventLabel[e.kind]} · ${esc(batch.rows[i].name)}</small>${esc(e.title)}</button>`).join("")||
    '<p class="muted">本批暂无关联的重要后续情报，原判公告请在个股中核对。</p>'}</section></div>
    </div>`;
  if($("close-mood")&&accessState?.state==="paired")loadRotation(batch,$("close-mood"),true);
  area.onclick=e=>{
    const btn=e.target.closest("button");
    if(!btn||batch!==run)return;
    const {jump,pick,notice,sector,result}=btn.dataset;
    if(jump){if(jump==="home")reset();navigate(jump);}
    if(result){reset();filter=result;navigate("home");}
    if(pick!=null||notice!=null)openStock(batch,batch.rows[Number(pick??notice)],pick==null?4:0);
    if(sector!=null){
      navigate("market");
      const detail=$("market-view").querySelectorAll(".sector-panel details")[Number(sector)];
      if(detail){detail.open=true;detail.scrollIntoView({block:"center"});}
    }
  };
  summarizeSession(batch);
}
