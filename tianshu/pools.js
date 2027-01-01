"use strict";
function poolQuery(batch){
  const r=batch.rows[0];
  return "/api/pools?"+new URLSearchParams({signal:r.signal_id,snapshot:r.snapshot_id});
}
const poolGroups=[["精选与扫描",0,5],["盘中与短线",5,11],["趋势与形态",11,17],["连板接力",17,22]];
const poolStates={ready:"本批已判",partial:"部分可判",missing:"待补证据",not_run:"未运行"};
let poolChoice=1, poolSearch="",poolRow;
function extendedEvidence(e){
  if(!e)return "";
  const n=e.values.length;
  return `<details class="proof-group"><summary class="section-head"><b>扩展因子 · 仅研究</b>
    <span>${n} / ${n+e.missing.length} 项有据 ${icon("down")}</span></summary>
    <p>取原判前十五分钟内实报，按有效分项的权重计算。缺项不补分，不改变正式评分、资格和顺序。</p>
    ${e.average===null?"":`<p>有效分项加权均分 ${esc(e.average)}</p>`}
    <p>${e.comparison!==null?`外供研究组合分 ${esc(e.baseline)} 占八成，扩展分占两成，研究对照 ${esc(e.comparison)}`:
       n<6?"有效项不足六项，暂停组合对照。":"缺同一时点的研究组合原分，暂停组合对照。"}</p>
    ${e.values.map(v=>`<div class="check"><b>${esc(v.name)}</b><span>${esc(v.score)} 分 · 权重 ${esc(v.weight)}</span></div>`).join("")}
    ${e.missing.length?`<p class="muted">缺证或过期 · ${esc(e.missing.join("、"))}</p>`:""}</details>`;
}
function dailyMeasurements(m){
  if(!m)return "";
  if(m.reason)return `<p class="muted">20 日研究量值 · ${esc(m.reason)}</p>`;
  return `<details class="proof-group"><summary class="section-head"><b>20 日研究量值</b>
    <span>${m.values.filter(i=>i.value!==null).length} 项可计算 ${icon("down")}</span></summary>
    <p>${esc(m.first_date)} 至 ${esc(m.last_date)} · 同口径日线的 20 次变化。方向未验证，不参与选股或调权。</p>
    ${m.values.map(i=>`<div class="check"><b>${esc(i.name)}</b>
      <span>${i.value===null?esc(i.reason):esc(i.value)+" · "+esc(i.unit)}</span></div>`).join("")}
    <p class="muted">成交量增减不代表资金净流向。非流动性按实际人民币成交额计算。</p></details>`;
}
function candidateEvidence(stock,market){
  if(!stock)return "";
  const lines=items=>items.map(m=>`<p>${esc(m.name)}${m.key==="flow"&&m.value!=null?(m.version.endsWith("-tdx")?"（收盘原件）":"（分单估算）"):""}　${m.value==null?esc(m.reason):esc(m.value)+esc(m.unit)}</p>`).join("");
  return `<details class="proof-group"><summary>收盘候选量值 · 仅研究</summary>
    <small>${esc(stock[0].version)} · 原始单位，未转分，不参与选股或风控。回撤越大风险越高。</small>
    <h4>个股</h4>${lines(stock)}<h4>同批市场</h4>${lines(market)}</details>`;
}
function shortResearch(m){
  if(!m)return "";
  if(m.paused)return '<p class="muted">同批风控暂停短线研究展示</p>';
  const display=x=>x===null?"待补":x===true?"符合":x===false?"不符合":x;
  return `<details class="proof-group"><summary class="section-head"><b>短线研究与偏好核对</b>
    <span>连续同口径 ${esc(m.days)} 根 ${icon("down")}</span></summary>
    <p>仅列可核对的单项，未列项未知。单项符合不代表整套战法成立，不计分、不入池、不解除风险。</p>
    <p>最多使用最近45根已核日线，递推指标从该窗口起算。缺原件或口径中断时截断。</p>
    ${m.days<45?"<p>箱体、放量突破、趋势交叉和趋势质量分别需 21、31、40、45 根连续同源日线及权益依据。</p>":""}
    ${m.facts.map(f=>`<div class="check"><b>${esc(f.name)}</b><span>${esc(display(f.result))}</span>
      <p>${esc(f.note)}</p></div>`).join("")}</details>`;
}
// Membership is frozen separately from eligibility and later holds.
function poolStateFor(row,m){
  if(row.status==="blocked"||m.status==="blocked"||row.risk_stop||row.event_hold==="block")return "风险拦截";
  if(m.revoked_at||("valid_until" in m&&!(Date.parse(m.valid_until)>Date.now()))||
     ("valid_from" in m&&!(Date.parse(m.valid_from)<=Date.now())))return "未生效或已失效";
  if(row.status==="no_match"||m.status==="no_match")return "原判未入选";
  if(row.status!=="eligible"||m.status!=="eligible"||row.event_hold||row.session_warning||
     row.sector_warnings?.length)return "观察或暂停";
  return m.active===true?"有效成员":"研究记录";
}
function samePoolStock(m,row){
  return row&&m.signal_id===row.signal_id&&m.entity_id===row.entity_id;
}
function poolOverview(pools,row,batch){
  const groups=new Set(), gaps=[], notes=[];
  if(new Set(pools.map(p=>p.name)).size!==22)gaps.push("本批池目录不完整");
  for(const pool of pools){
    if(pool.state!=="ready")gaps.push(esc(pool.name)+" · "+(poolStates[pool.state]||"待核"));
    const members=pool.members.filter(m=>samePoolStock(m,row));
    const inactive=(pool.inactive||[]).filter(m=>samePoolStock(m,row));
    if(!members.length&&!inactive.length)continue;
    const reasons=[...new Set([...members,...inactive].flatMap(m=>m.reasons))];
    const labels=new Set(members.map(m=>poolStateFor(row,m)));
    const state=inactive.length?"未生效或已失效":labels.size===1?[...labels][0]:"状态待核";
    const counted=pool.state==="ready"&&state==="有效成员";
    if(counted)groups.add(pool.name);
    notes.push(`<p><b>${esc(pool.name)}</b> · ${state}${pool.state==="ready"?"":" · "+(poolStates[pool.state]||"待核")}
      <br><small>${esc(reasons.join(" · "))}</small></p>`);
  }
  const total=groups.size?("完整池内有效记录 "+groups.size+" 池"):
    gaps.length?"缺证或未运行，无法确认完整命中数":"完整池内无有效成员记录";
  const label=batch.mode==="historical"?"历史回放 · ":batch.expired?"已过期 · ":"";
  return `<details class="proof-group" open><summary>跨池核对 · ${label}${total}</summary>
    <small>日线正式资格见原判，按本批池名去重。研究、观察、失效及部分名单单列。多池可共享依据，数量不代表独立信号或推荐。</small>
    ${notes.join("")}
    ${gaps.length?`<details><summary>部分或未核齐的池（${gaps.length}）</summary>${gaps.map(g=>`<p>${g}</p>`).join("")}</details>`:""}
    </details>`;
}
function poolCodes(pool,members,records){
  // The focus list may include personal entries. Never copy from it.
  if(pool.state!=="ready"||pool.name==="重点跟踪")return [];
  const inactive=new Set((pool.inactive||[]).map(m=>m.entity_id));
  const codes=new Set();
  for(const m of members){
    const r=records.get(m.signal_id);
    if(!samePoolStock(m,r)||poolStateFor(r,m)!=="有效成员")inactive.add(m.entity_id);
  }
  for(const m of members){
    if(inactive.has(m.entity_id)||typeof m.entity_id!=="string")continue;
    const match=/^(?:SH|SZ):stock:([0-9]{6})$/.exec(m.entity_id);
    if(match)codes.add(match[1]);
  }
  return [...codes];
}
function poolCopyControl(host,batch,pool,members,records){
  host.replaceChildren();
  const paired=info=>info?.state==="paired"&&Date.parse(info.expires_at)>Date.now();
  if(!paired(accessState))return;
  const heads=accessState.heads;
  const current=()=>batch===run&&batch.mode==="daily"&&batch.expired===false&&
    !!batch.batch_ref&&batch.batch_ref===accessState?.heads?.close&&
    Number.isFinite(nextRead)&&Date.now()<nextRead&&!exiting&&!document.hidden;
  const codes=current()?poolCodes(pool,members,records):[];
  const scope=batch.trade_date+" · "+pool.name+" · 当前筛选";
  const button=document.createElement("button"), note=document.createElement("small");
  button.type="button";
  button.className="text-link";
  button.textContent="复制证券代码";
  button.disabled=!codes.length;
  note.setAttribute("role","status");
  note.textContent=scope+" · "+(codes.length?("仅有效成员 "+codes.length+" 只，六位代码，每行一个"):
    !current()?"仅当日最新有效批次可复制":pool.name==="重点跟踪"?"跟踪记录不复制":
    pool.state!=="ready"?"名单未核齐，暂停复制":"无可复制的有效成员");
  host.append(button,note);
  if(!codes.length)return;
  button.onclick=async()=>{
    const valid=()=>button.isConnected&&paired(accessState)&&current()&&section==="pools"&&
      poolCodes(pool,members,records).join()===codes.join();
    if(!valid()){button.disabled=true;note.textContent="状态已变化，请刷新核对";return;}
    button.disabled=true;
    try{
      const res=await apiFetch("/api/access",{cache:"no-store"});
      const info=res.ok&&await res.json();
      if(!valid()||!paired(info)||info.expires_at!==accessState.expires_at||
         ["close","event","tape","notice"].some(k=>!info.heads||info.heads[k]!==heads[k]))throw Error();
    }catch{
      note.textContent=scope+" · 未复制，请刷新核对权限及最新批次";
      return;
    }
    const text=codes.join("\n");
    try{
      await navigator.clipboard.writeText(text);
      if(valid())note.textContent=scope+" · 已复制 "+codes.length+" 个证券代码";
    }catch{
      if(!valid())return;
      const field=document.createElement("textarea");
      field.readOnly=true;
      field.rows=Math.min(6,codes.length);
      field.setAttribute("aria-label","手动选择证券代码");
      field.value=text;
      note.textContent=scope+" · 未自动复制，请手动选择以下 "+codes.length+" 个代码";
      host.append(field);
      field.focus();
      field.select();
      return;
    }
    button.disabled=!valid();
  };
}
function renderPools(area,data){
  const batch=run;
  if(!data){
    $("caption").textContent="此批留档没有当时的选股池结果，保留原日线判定。";
    area.replaceChildren();
    return;
  }
  const records=new Map(batch.rows.map(r=>[r.signal_id,r]));
  if(data.rows.length!==batch.rows.length||data.as_of!==batch.as_of||
    data.rows.some(f=>records.get(f.signal_id)?.snapshot_id!==f.snapshot_id))throw Error();
  const details=new Map(data.rows.map(x=>[x.signal_id,x]));
  const momentum=data.pools.find(p=>p.name==="盘中动量");
  const filters=new Map((momentum?.prefilter||[]).map(x=>[x.signal_id,x]));
  const relayFacts=new Map(data.pools.flatMap(p=>(p.screen||[]).map(f=>[f.signal_id,{...f,name:p.name,group:"收盘接力"}])));
  $("caption").textContent="判定于 "+stamp(data.as_of)+" · 仅统计本批 "+batch.rows.length+" 只 · 研究命中不改变原入选资格";
  const metric=p=>p.state==="ready"?p.members.length+" 只":p.members.length?"已知 "+p.members.length+" 只":poolStates[p.state];
  area.innerHTML=`<div class="pool-layout"><aside class="data-panel panel">
    ${poolGroups.map(([label,start,end])=>`<section><h3>${label}</h3><div class="pool-options">${
      data.pools.slice(start,end).map((p,i)=>`<button data-pool="${i+start}" aria-pressed="${poolChoice===i+start}">
      ${esc(p.name)}<small>${metric(p)}</small></button>`).join("")}</div></section>`).join("")}</aside>
    <div class="pool-main"><section class="data-panel panel">
    <div class="section-head"><h2 id="pool-title"></h2>
    <label class="search"><input id="filter-pool" type="search" placeholder="搜索本批证券" aria-label="搜索本批证券"></label></div>
    <div id="pool-status"></div><div id="pool-copy"></div><div id="pool-members"></div></section>
    <section class="data-panel panel"><div class="section-head"><h2>逐股核对</h2>
    <label class="calendar"><select id="pool-stock" aria-label="本批证券"></select></label></div><div id="pool-facts"></div></section>
    </div></div>`;
  $("filter-pool").value=poolSearch;
  function showFacts(){
    const row=records.get(poolRow), node=$("pool-facts");
    if(!row){node.innerHTML='<p class="empty">本批无符合搜索条件的证券</p>';return;}
    const proof=details.get(poolRow);
    const facts=[...proof.patterns,{...proof.scan,group:"全市场扫描",name:"模型前初筛"}];
    if(filters.has(poolRow))facts.push({...filters.get(poolRow),group:"盘中动量",name:"扫描时量价初筛"});
    if(relayFacts.has(poolRow))facts.push(relayFacts.get(poolRow));
    if(proof.wash)facts.push({...proof.wash,group:"洗盘观察",name:"洗盘、中继与吸筹核对"});
    const groups=[...new Set(facts.map(x=>x.group))];
    node.innerHTML=`<div class="section-head"><span>日线原判 ${badge(row.original_status||row.status)}　${esc(row.reasons.map(readable).join(" · "))}</span>
      <button class="text-link" data-open-stock="${esc(poolRow)}">查看原判与行情 →</button></div>
      ${row.original_status?`<p>后续核对 ${badge(row.status)}</p>`:""}
      ${row.event_hold?`<p class="warning">${row.event_hold==="block"?"后续情报触发风险拦截":"后续情报待复核，机会已暂停"}</p>`:""}
      ${row.session_warning?`<p class="warning">${esc(row.session_warning)}</p>`:""}
      ${row.sector_warnings?.length?`<p class="warning">板块风险待复核 · ${esc(row.sector_warnings.join(" · "))}</p>`:""}
      ${accessState?.state==="paired"&&Date.parse(accessState.expires_at)>Date.now()?poolOverview(data.pools,row,batch):""}
      <p class="muted">${proof.history_count?"本次连续窗口 "+proof.history_count+" 根，始于 "+esc(proof.first_date):"缺当日完整价格区间，未接续历史窗口"}
      ${data.session_at?" · 盘中批次 "+esc(clock(data.session_at)):" · 无同批盘中留档"}</p>
      ${(proof.intraday_signals||[]).map(s=>`<p>盘中信号 ${esc(s.signal_id.slice(0,10))} · 第 ${s.version} 版 · ${esc(s.state)}
        <br>${esc(s.name)} · ${esc(clock(s.first_at))} · 原判 ${price(s.first_price)} 元
        <br>${esc(s.reasons.join(" · "))}</p>`).join("")}
      ${Object.entries(proof.frontier||{}).map(([name,entry])=>
        `<details class="proof-group"><summary class="section-head"><b>${esc(name)} · 原模型</b>
        <span>${({calculated:"已核算",excluded:"未通过",missing:"待补"})[entry.state]} ${icon("down")}</span></summary>
        <p>${esc(entry.reasons.join(" · "))}</p>
        ${entry.up3_pct!=null?`<small>次日收涨至少 3% 的独立估计 ${esc(entry.up3_pct)}%</small>`:""}
        <p class="muted">逐股估计不授予入选资格，名单须另核同批全量结果。</p></details>`).join("")}
      ${extendedEvidence(proof.extended)}
      ${dailyMeasurements(proof.research_values)}
      ${shortResearch(proof.short_research)}
      ${candidateEvidence(proof.candidate_values,data.candidate_market)}
      ${groups.map(group=>{
        const tests=facts.filter(t=>t.group===group),known=tests.filter(t=>t.hit!==null).length;
        const n=tests.filter(t=>t.hit).length;
        return `<details class="proof-group"><summary class="section-head"><b>${esc(group)}</b><span>${
          tests.every(t=>t.risk_blocked)?"原判风险拦截":known===tests.length?n+" 项满足":known?n+" 项已满足，"+(tests.length-known)+" 项缺证":"待补证据"} ${icon("down")}</span></summary>
          ${tests.map(t=>`<div class="check"><b>${esc(t.name)}</b><span class="${t.hit?"hit":"muted"}">${
            t.risk_blocked?"风险拦截":t.hit===null?"待补":t.hit?"满足":"未满足"}</span><p>${esc(t.reasons.join(" · "))}</p></div>`).join("")}</details>`;
      }).join("")}`;
  }
  function choose(){
    const pool=data.pools[poolChoice];
    area.querySelectorAll("[data-pool]").forEach(b=>b.setAttribute("aria-pressed",Number(b.dataset.pool)===poolChoice));
    $("pool-title").textContent=pool.name;
    $("pool-status").innerHTML=`<div class="muted">${poolStates[pool.state]} · ${esc(pool.reason)}${
      pool.state==="partial"?" · 有 "+pool.missing+" 只证据不完整":""}</div>${
      pool.name==="洗盘观察"&&data.wash_digest?`<details class="proof-group"><summary>本批跟踪摘要</summary>
      <p class="muted">仅用于下一交易日核对连续性。原始资金与跟踪记录留在本机。</p>
      <code>${esc(data.wash_digest)}</code></details>`:""}`;
    const search=poolSearch.trim().toLowerCase();
    const visible=r=>localSearch(r,search);
    const rows=batch.rows.filter(visible);
    const members=pool.members.filter(m=>visible(records.get(m.signal_id)));
    poolCopyControl($("pool-copy"),batch,pool,members,records);
    const inactive=(pool.inactive||[]).filter(m=>visible(records.get(m.signal_id)));
    const personal=(pool.session_focus||[]).filter(m=>visible(records.get(m.signal_id)));
    const entry=m=>{
      const r=records.get(m.signal_id);
      return `<button class="pool-item" data-pool-member="${esc(m.signal_id)}">
        <span><b>${esc(r.name)}</b><small>${esc(code(r))} · ${esc(r.sector)}</small></span>
        <span>${price(r.price)}　<span class="${changeClass(r)}">${esc(r.pct)}%</span></span>
        ${badge(r.risk_stop||r.event_hold?r.status:m.status||r.status)}<small>${esc(m.reasons.join(" · "))}</small></button>`;
    };
    $("pool-members").innerHTML=(members.map(entry).join("")||
      `<p class="empty">${pool.members.length?"当前搜索没有匹配结果":pool.state==="ready"?"本批 0 只命中":"暂无可确认的名单"}</p>`)
      +(inactive.length?`<details><summary>${pool.name==="重点跟踪"&&!pool.session_focus?"退出或失效的重点记录":"未生效或已失效的原记录"}</summary>${inactive.map(entry).join("")}</details>`:"")
      +(personal.length?`<details><summary>盘中重点记录（不计入扫描名单）</summary>${personal.map(entry).join("")}</details>`:"");
    if(!rows.includes(records.get(poolRow)))poolRow=members[0]?.signal_id||rows[0]?.signal_id;
    $("pool-stock").replaceChildren(...rows.map(r=>new Option(r.name+" · "+code(r),r.signal_id)));
    if(poolRow)$("pool-stock").value=poolRow;
    showFacts();
  }
  $("filter-pool").oninput=e=>{poolSearch=e.target.value;choose();};
  $("pool-stock").onchange=e=>{poolRow=e.target.value;showFacts();};
  area.onclick=e=>{
    const select=e.target.closest("[data-pool]"), member=e.target.closest("[data-pool-member]"), open=e.target.closest("[data-open-stock]");
    if(select){
      poolChoice=Number(select.dataset.pool);poolRow=null;choose();
      if(matchMedia("(max-width:850px)").matches)$("pool-title").scrollIntoView({block:"center"});
    }
    if(member){
      poolRow=member.dataset.poolMember;$("pool-stock").value=poolRow;showFacts();
      $("pool-facts").scrollIntoView({block:"start"});
    }
    if(open)openStock(batch,records.get(open.dataset.openStock));
  };
  choose();
}
