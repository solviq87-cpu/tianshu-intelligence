"use strict";
let reviewSelection;
const reviewKey=r=>JSON.stringify([r.trade_date,r.mode,r.batch_id]);
let reviewView={};
function restoreReviewPage(){
  const k="ts-close-view";
  try{
    const raw=sessionStorage.getItem(k);
    sessionStorage.removeItem(k);
    if(raw&&performance.getEntriesByType("navigation")[0]?.type==="reload"){
      const v=JSON.parse(raw);
      if(v.until&&v.until===accessState.expires_at&&Date.now()-v.at>=0&&Date.now()-v.at<60000&&
        typeof v.query==="string"&&Number.isSafeInteger(v.page)&&v.page>=0&&typeof v.key==="string"&&
        Array.isArray(JSON.parse(v.key))&&JSON.parse(v.key).length===3&&JSON.parse(v.key).every(x=>typeof x==="string")){
        reviewSelection=v.key;reviewView=v;section="review";
      }
    }
  }catch{}
  window.addEventListener("pagehide",()=>{
    try{
      sessionStorage.removeItem(k);
      if(!exiting&&section==="review"&&accessState?.state==="paired"&&$("review-search")&&
         $("review-content").getBoundingClientRect().top<innerHeight){
        sessionStorage.setItem(k,JSON.stringify({...reviewView,until:accessState.expires_at,at:Date.now(),y:window.scrollY}));
      }
    }catch{}
  });
}
function reviewBreadth(m){
  const s=m?.summary??m;
  return ["up","down","flat"].map((k,i)=>["上涨","下跌","平盘"][i]+" "+
    (Number.isSafeInteger(s?.[k])&&s[k]>=0?s[k]:"待核")).join(" · ");
}
function reviewNews(t){
  const events=t.related_events||[];
  if(!events.length)return t.limit_state==="收盘涨停"?"<p>涨停原因待核 · 无关联原文记录，不能排除催化。</p>":"";
  return '<details><summary>关联消息 '+events.length+' 条 · 因果待核</summary>'+
    events.map(e=>"<p>"+esc(e.disclosure)+" · "+esc(e.available)+" · 实际入档 "+esc(stamp(e.imported_at))+"</p>"+newsCard(e)).join("")+"</details>";
}
function reviewSlice(rows,view,groups){
  const query=view.query.trim().toUpperCase(), indices=groups.get(view.filter);
  const hits=[];
  for(let n=0;n<(indices?.length??rows.length);n++){
    const i=indices?indices[n]:n,t=rows[i];
    if(!query||[t.name,t.entity_id,t.sector,code(t)].some(x=>x&&x.toUpperCase().includes(query)))hits.push(i);
  }
  const pages=Math.ceil(hits.length/30);
  view.page=Math.min(view.page,Math.max(0,pages-1));
  return {total:hits.length,pages,items:hits.slice(view.page*30,view.page*30+30)};
}

function reviewRiskEvidence(risk){
  return risk.map(([name,state,reason])=>`<p>${esc(name)} · ${
    state==="block"?"拦截":state==="clear"?"通过":"资料不足"} · ${esc(reason)}</p>`).join("");
}
function reviewPendingResearch(row){
  if(!Object.hasOwn(row,"research_pending"))return '<p class="muted">原留档未记录研究缺证明细。</p>';
  return row.research_pending.map(p=>`<p class="${p.risk_blocked?"warning":"muted"}">${p.risk_blocked?"研究风险拦截":"研究缺证"} · ${esc(p.group)} · ${esc(p.name)} · ${esc(p.reasons.join(" · "))}</p>`).join("");
}
function followPrice(hit){
  const p=hit.after;
  if(!p)return '<small>首次时点或同口径量价待核，未作后验。</small>';
  const board=p.first_seal_after==null?"":p.first_seal_after?" · 首封在核实之后":" · 首封不晚于核实，未提前发现";
  const path=p.mae_pct!=null?"完整分钟最大不利变化 "+esc(p.mae_pct)+"%":
    p.minutes?"已见不利变化 "+esc(p.observed_adverse_pct)+"%，完整路径待核":"缺后续分钟，最大不利变化待核";
  return `<small>核实于 ${esc(clock(p.checked_at))} · 至收盘 ${esc(p.direction)} ${esc(p.close_change_pct)}%${board}
    <br>${path} · 后续整分钟 ${p.minutes} / ${p.expected_minutes}${p.partial_first?"，未计判定所在的残分钟":""}</small>`;
}
function reviewComparisons(summary){
  if(summary.limit_proved==null)return "";
  const totals=Object.entries(summary.comparisons).map(([kind,n])=>esc(kind)+" "+n+" 只");
  const count=(n,known)=>known?n+" 只，已核 "+known+" / "+summary.total:"待核";
  return `<p>收盘涨停 ${count(summary.close_limit,summary.limit_proved)} · 未涨停强势股 ${count(summary.unsealed_strong,summary.strong_checked)}</p>
    <small>强势股须当日收涨且命中原强势趋势形态。缺少限价或行情冲突的股票不计入。</small>
    ${totals.length?"<p>"+totals.join(" · ")+"</p>":""}`;
}
function frozenMarket(link, names){
  if(!link)return "";
  const m=link.market;
  const pct=x=>x==null?"待核":esc(x)+"%";
  const stock=k=>esc(names.get(k)||"身份待核");
  const state=s=>s.mainline_conflict?"主线证据冲突":s.leadership==="active"?
    "强势 "+s.leading_days+" 日":s.leadership==="fading"?"退潮":"主线待核";
  const net=n=>n==null?"待核":esc(moneyShort(n));
  const groups=link.sectors.map(s=>{
    const roles=s.observed_roles.map(r=>stock(r.entity_id)+" · "+
      (s.conflicts.includes(r.entity_id)?"梯队冲突待核":esc(r.role)+" · "+esc(r.basis||"依据待核"))).join("　");
    return `<details class="check"><summary>${s.kind==="concept"?"概念":"行业"} · ${esc(s.name)} · ${state(s)}</summary>
      <p>成分时点 ${s.effective_at?esc(stamp(s.effective_at)):"待核"} · 等权 ${pct(s.mean_pct)} · 成交 ${s.volume==null?"待核":esc(s.volume)+" 股"} · 金额 ${net(s.amount_cny)}</p>
      <p>触板未封 ${s.opened??"待核"} · 跌停 ${s.down_limit??"待核"} · 概念成分可重叠，净流不跨组相加。</p>
      <p>${esc(s.leadership_basis)} · 覆盖 ${s.count} / ${s.size} 只</p>
      <p>同组上涨占比 ${pct(s.breadth_pct)} · 相对市场 ${s.relative_pct==null?"待核":esc(s.relative_pct)+" 个百分点"}</p>
      <p>封板 ${s.sealed??"待核"} · 量变化 ${pct(s.volume_change_pct)} · 额变化 ${pct(s.amount_change_pct)}</p>
      <p>披露净流 ${net(s.net_cny)} · 较前日变化 ${net(s.flow_change_cny)}</p>
      ${roles?"<p>"+roles+"</p>":""}</details>`;
  }).join("");
  return `<p>市场等权涨跌 ${pct(m.profit_pct)} · 昨涨停股当日平均涨跌 ${m.previous_sealed_count===0?"昨日无涨停":pct(m.previous_sealed_return_pct)}</p>
    <small>按当时完整覆盖计算，与策略收益和实际成交分列。</small>
    <p>封板 ${m.sealed??"待核"} · 触板未封 ${m.opened??"待核"} · 跌停 ${m.down_limit??"待核"} · 晋级率 ${pct(m.promotion_pct)}</p>
    ${m.facts.map(s=>"<p>"+esc(s)+"</p>").join("")}
    ${groups?'<details><summary>主线、资金与梯队 · '+link.sectors.length+' 组</summary>'+groups+'</details>':""}
    ${link.focus.length?"<p>次日重点核价候选 · "+link.focus.map(stock).join("、")+"</p><small>仅在核准名册和已有额度内复查，不能据此入选。</small>":""}`;
}
function boardReview(r,groups=new Map()){
  if(r.state!=="已冻结")return "";
  const rows=r.rows, m=r.linkage?.market;
  const group=(label,known,pick)=>{
    let count=0;
    const selected=[];
    rows.forEach((t,i)=>{if(known(t)){count++;if(pick(t))selected.push(i);}});
    if(!count)return `<p>${label} · 缺少可核样本</p>`;
    groups.set(label,selected);
    return `<button data-review-group="${esc(label)}">${label} · ${selected.length} 只 · 可核 ${count}/${rows.length}</button> `;
  };
  const upper=t=>!!t.limit_state, seal=t=>t.limit_state==="收盘涨停";
  const graded=t=>seal(t)&&t.streak!=null;
  const path=t=>upper(t)&&t.board&&Number.isInteger(t.board.breaks)&&typeof t.board.sealed==="boolean";
  const n=m?.sealed!=null&&m?.opened!=null?m.sealed+m.opened:null;
  const rate=n?(100*m.sealed/n).toFixed(2)+"%":n===0?"当日无触板分母":"待核";
  return `<section class="panel data-panel"><h2>涨跌停、封板轨迹与梯队</h2>
    <p>逐股使用当日有效限价 · 收盘封板占触板 ${rate} · 最高 ${m?.height??"待核"} 板</p>
    <p>触板未封不等于有开板记录。以下晋级为收盘梯队，原战法名单以当时母榜和筛选证据为准。</p>
    ${(m?.ladder||[]).map(x=>`<p>${x.level} 进 ${x.level+1} · ${x.promoted}/${x.total} · ${esc(x.pct)}%</p>`).join("")||"<p>逐档晋级分母待核</p>"}
    ${(r.linkage?.cohorts||[]).map(x=>`<p>${esc(x)}</p>`).join("")}
    ${group("涨停",upper,seal)}
    ${group("一字板",t=>typeof t.one_price==="boolean",t=>t.one_price)}
    ${group("非一字封板",t=>typeof t.one_price==="boolean",t=>!t.one_price)}
    <small>非一字封板不能直接认定为换手充分。封板轨迹仅按已核分时记录。</small>
    ${group("有据无限价",t=>t.no_price_limit===true||upper(t),t=>t.no_price_limit===true)}
    ${group("限价或日线待核",()=>true,t=>!t.no_price_limit&&(!upper(t)||typeof t.at_lower!=="boolean"))}
    ${group("原判入选",t=>!!t.status,t=>t.status==="eligible")}
    ${group("原判观察",t=>!!t.status,t=>t.status==="observe")}
    ${group("原规则未选",t=>!!t.status,t=>t.status==="no_match")}
    ${group("跌停",t=>typeof t.at_lower==="boolean",t=>t.at_lower)}
    ${group("触板未封",upper,t=>["触板未封","炸板"].includes(t.limit_state))}
    ${group("炸板未封",path,t=>t.limit_state==="炸板"&&!t.board.sealed&&t.board.breaks>0)}
    ${group("开板后回封",path,t=>seal(t)&&t.board.breaks>0&&t.board.sealed)}
    ${["首板","一进二","二进三","四板及以上"].map((name,i)=>group(name,graded,t=>i===3?t.streak>=4:t.streak===i+1)).join("")}
    ${group("未封板强势",t=>typeof t.unsealed_strong==="boolean",t=>t.unsealed_strong)}
    ${group("信号撤回或更正",t=>t.intraday_signals?.length,t=>t.intraday_signals.some(s=>/撤回|更正|失效/.test(s.state)))}
    ${group("风险拦截或暂停",t=>!!t.status,t=>t.risk_stop||t.event_hold||t.status==="blocked")}
    ${group("强势但原规则未选",t=>t.status==="no_match"&&upper(t),t=>seal(t)||t.unsealed_strong)}
    ${group("高位断板回看",t=>t.prior_chain!=null&&upper(t),t=>t.prior_chain>=2&&!seal(t))}
    ${group("原计划复核对象",t=>!!r.next_date&&t.candidate!=null,t=>t.candidate)}
    <small>仅展示当时冻结的计划。风险、资格、同钟报价与事件须重新确认，拦截或更正后暂停适用。后续开盘及失效记录见逐股复盘。</small>
    </section>`;
}
function renderReview(area,reviews){
  if(!reviews.length){
    reviewView={};
    $("caption").textContent="尚无正式收盘复盘。历史复算与原判留档分开显示。";
    area.innerHTML='<section class="panel data-panel"><h2>正式收盘复盘未运行或无可见留档</h2><p>尚无可核批次，不能判为零命中。下方如有历史观察，仅供复算。</p></section>';
    return;
  }
  $("caption").textContent="按收盘时点冻结 · 后续变化单列 · 计划仅供复核";
  const key=reviewKey;
  const omitted=reviewSelection&&!reviews.some(r=>key(r)===reviewSelection);
  if(omitted)$("caption").textContent="所选批次已不可见，当前显示最近可见留档。";
  let index=reviews.findIndex(r=>key(r)===reviewSelection);
  if(index<0){index=reviews.findIndex(r=>!r.catalog_only);reviewSelection=undefined;}
  const days=[...new Set(reviews.map(r=>r.trade_date))];
  area.innerHTML=`<section class="panel data-panel review-picker">
    <label>交易日<select id="review-date" aria-label="复盘交易日"></select></label>
    <label>收盘记录<select id="review-run" aria-label="复盘批次"></select></label>
    <span class="muted" id="freeze-state"></span></section><div id="review-content"></div>`;
  $("review-date").replaceChildren(...days.map(day=>new Option(day+(day===days[0]?" · 最近留档":""),day)));
  $("review-date").value=reviews[index].trade_date;
  function pick(){
    const options=[];
    reviews.forEach((r,i)=>{
      if($("review-date").value===r.trade_date)options.push(new Option(mode(r)+" · "+clock(r.as_of),i));
    });
    $("review-run").replaceChildren(...options);
    if($("review-date").value===reviews[index].trade_date)$("review-run").value=index;
    draw();
  }
  function draw(){
    index=Number($("review-run").value);
    const r=reviews[index], c=r.coverage, m=r.market;
    if(r.catalog_only){reviewSelection=key(r);workspacePage("/api/reviews",renderReview);return;}
    const groups=new Map();
    const readOnly=r.mode!=="daily"||r.expired;
    $("mode").textContent=mode(r);
    $("freeze-state").textContent=r.state+(r.captured_at?" · 记录于 "+stamp(r.captured_at):"");
    const metric=(k,v,t)=>`<div><small>${k}</small><strong>${v}</strong><small>${t}</small></div>`;
    const total=c.total, stockNames=new Map(r.rows.map(t=>[t.entity_id,t.name]));
    const memberGroups=new Map();
    for(const s of r.linkage?.sectors||[]){
      for(const id of s.members||[]){
        if(!memberGroups.has(id))memberGroups.set(id,[]);
        memberGroups.get(id).push((s.kind==="concept"?"概念":"行业")+" · "+s.name);
      }
    }
    const blocks=r.rows.filter(t=>t.candidate&&t.event_hold).length;
    const holdNote=t=>!t.event_hold?"":" · "+(t.event_hold==="block"?"关联事件风险拦截":"关联事件待复核")+
      (t.candidate?"，暂停适用":"");
    const next=r.next_date?esc(r.next_date):"待核日历";
    $("review-content").innerHTML=`<div class="panel figures">
      ${metric("原判入选 / 本批",(c.observe&&!c.eligible?"—":c.eligible)+" / "+total,"仅观察 "+c.observe+" 只")}
      ${metric("风险核实",c.risks+" / "+total,"原拦截 "+c.blocked+" 只")}
      ${metric("开盘撮合有据",c.matched+" / "+total,"竞价指示有据 "+c.indicative+" 只")}
      ${metric("次日资格有据",c.applicable+" / "+total,"待补 "+c.applicable_missing+" 只")}
    </div>
    <div class="personal-grid review-summary">
      <section class="panel data-panel"><div class="section-head"><h2>收盘环境</h2>
        <small>原规则 ${esc(r.version||"版本未记录")}</small></div>
        ${m?`<p>本批${reviewBreadth(m)}</p>
        <p>市场情绪 ${r.sentiment==null?"缺证":esc(r.sentiment)+" 分"} · ${r.breadth?"全市场合格覆盖 "+r.breadth.qualified_observed+" / "+r.breadth.universe_size:"未提供全市场分母"}</p>
        ${regimeFacts(r.regime)}
        ${frozenMarket(r.linkage,stockNames)}
        ${reviewComparisons(c)}
        ${r.indexes.map(i=>`<p>${esc(i.name)}　${esc(i.pct)}%</p>`).join("")}
        <details><summary>板块表现 · ${(m.sectors||[]).length} 个</summary>
        ${(m.sectors||[]).map(s=>`<p>${esc(s.name)} · 本批等权 ${esc(s.mean_pct)}% · ${s.count} / ${s.size??"分母未知"}</p>`).join("")}</details>`:"无原始盘面复盘"}
        <p class="muted">${r.session_at?"盘中批次 "+esc(clock(r.session_at))+" · 回包失败 "+r.session_failures+" 条":"无同批盘中证据"}</p>
        ${r.ladder.length?r.ladder.map(l=>`<p>已核 ${l.streak} 板　${l.members.length+" 只"}</p>`).join(""):"<p>未取得收盘封板梯队证据</p>"}
      </section>
      <section class="panel data-panel"><div class="section-head"><h2>次日复核</h2>
        <small>${readOnly?"只读留档":"原计划"}</small></div>
        <h3>${next}</h3>
        <p>${!r.next_date?"尚缺当时可知的下一交易日，未生成名单。":c.candidates?
          "原计划列入复核 "+c.candidates+" 只，次日仍须重新核实风险。":c.applicable_missing?"资料不足，暂无确认复核对象。":"原计划中无可复核对象。"}</p>
        <p>${blocks?"原计划内有 "+blocks+" 只出现风险或待核事项，原计划暂停适用。":""}</p>
        ${r.next_source?`<small>${esc(r.next_source)} · 源 ${esc(stamp(r.next_source_time))} · 已知 ${esc(stamp(r.next_known_at))}</small>`:""}
        <p class="muted">原计划未使用次日开盘价。后续核实的开盘另列，不推算可成交价。</p>
      </section></div>
      ${boardReview(r,groups)}
      <section class="panel data-panel"><div class="section-head"><h2>逐股复盘</h2><small>保留当时入选与未入选原因</small></div>
      <p class="muted">按首次核实时点对照之后的行情，涨跌幅不代表成交收益或预测概率。</p>
      <label>名称、代码或板块 <input type="search" id="review-search" maxlength="80"></label>
      <label>复盘范围 <select id="review-filter"></select></label>
      <p id="review-count" role="status"></p><button id="review-prev">上一页</button> <button id="review-next">下一页</button>
      <div id="review-rows"></div></section>`;
    const search=$("review-search"),filter=$("review-filter");
    if(reviewView.key!==key(r))reviewView={key:key(r),query:"",filter:"",page:0};
    const view=reviewView;
    filter.replaceChildren(new Option("全部股票",""),...[...groups].map(([name,ids])=>new Option(name+" · "+ids.length,name)));
    if(!groups.has(view.filter))view.filter="";
    filter.value=view.filter;search.value=view.query;
    function refresh(){
      const {total,pages,items}=reviewSlice(r.rows,view,groups);
      $("review-count").textContent=total?"匹配 "+total+" 只 · 第 "+(view.page+1)+" / "+pages+" 页":
        view.query?"当前范围没有匹配股票":!r.rows.length?"本批无逐股留档":"可核样本中零命中";
      $("review-prev").disabled=!view.page;$("review-next").disabled=view.page+1>=pages;
      $("review-rows").innerHTML=items.map(i=>{const t=r.rows[i];return `<article class="check">
        <div class="section-head"><button class="text-link" data-review-stock="${i}">${esc(t.name||code(t))}　${esc(code(t))} →</button>
          <span>原判 ${t.price?price(t.price)+" 元":"价缺失"}　${badge(t.status)}</span></div>
        <p>${esc(t.sector||"板块待核")} · ${esc(t.reasons.join(" · "))}</p>
        <p>${t.no_price_limit?"当日有据无限价":t.at_lower===true?"收盘跌停":t.at_lower===false?"未收跌停":"跌停价待核"}${t.prior_chain!=null?" · 昨 "+t.prior_chain+" 板":""}
        · 成交额 ${t.close_amount!=null?esc(moneyShort(t.close_amount)):"待核"}</p>
        ${memberGroups.has(t.entity_id)?`<details><summary>当批关联行业与概念</summary>${esc(memberGroups.get(t.entity_id).join("、"))}</details>`:""}
        ${reviewNews(t)}
        ${t.limit_state==="收盘涨停"?`<button class="text-link" data-review-stock="${i}" data-notice-tab>核对原判公告及后续原文 →</button>`:""}
        ${t.sector_warnings?.length?"<p>板块联动风险 · "+esc(t.sector_warnings.join(" · "))+"</p>":""}
        ${t.risk_stop?`<p class="warning">${esc(t.risk_stop.reasons.join(" · "))} · 已知于 ${esc(stamp(t.risk_stop.known_at))}，收盘仍未解除。</p>`:""}
        ${t.limit_state?`<p>${esc(t.limit_state)}${t.unsealed_strong?" · 未涨停强势股":""}${t.comparison?" · "+esc(t.comparison):""}</p>`:""}
        ${t.board?`<p>首封 ${esc(clock(t.board.first_at))} · 末封 ${esc(clock(t.board.last_at))} · 开板 ${t.board.breaks} 次 · 收盘封单 ${t.board.seal_shares} 股</p>`:""}
        ${(t.screens||[]).map(s=>`<p>${esc(s.name)} · ${esc(s.phase)}　首次${screenTime(s.first_at,s.first_checked_at)}
          按 ${price(s.first_price)} 元筛出${s.first_source_time?" · 源时 "+esc(clock(s.first_source_time)):""} · 筛选留档状态 ${esc(s.state)}</p>
          ${(t.intraday_signals||[]).some(e=>e.phase===s.phase&&e.name===s.name&&e.first_price===s.first_price&&e.first_source_time===s.first_source_time)?"":followPrice(s)}`).join("")}
        ${(t.intraday_signals||[]).map(s=>`<p>盘中信号 ${esc(s.signal_id.slice(0,10))} · 第 ${s.version} 版 · ${esc(s.state)}
          <br>原判 ${esc(clock(s.first_at))} · ${price(s.first_price)} 元 · 低于 ${price(s.invalid_below_cny)} 元失效
          ${s.changes?.length?"<br>"+signalChanges(s):""}
          <br>${esc(s.reasons.join(" · "))}</p>${followPrice(s)}`).join("")}
        <p>原计划 · ${esc(t.plan)}${holdNote(t)}</p>
        ${laterOpening(r.later_openings?.[t.signal_id])}
        <details><summary>当日依据与风险</summary>
          ${(t.focus_changes||[]).map(reason=>`<p>盘中重点 · ${esc(reason)}</p>`).join("")}
          ${(t.screens||[]).map(s=>`<p>${esc(s.name)} · 原第 ${s.first_rank} 名 · ${esc(s.first_reasons.join(" · "))}</p>`).join("")}
          <p>竞价指示 ${t.indicative?price(t.indicative)+" 元":"缺证"} · 撮合 ${t.matched?price(t.matched)+" 元":"缺证"} · 收盘封板 ${t.streak?t.streak+" 板":"未确认"}</p>
          ${t.hits.length?"<p>原日线命中 · "+esc(t.hits.join("、"))+"</p>":""}
          ${t.trend_watch?"<p>次日趋势观察 · "+esc(t.trend_watch.pools.join("、"))+"，待核次日名册及风险，仅用重点余量。</p>":""}
          ${t.research.length?"<p>独立研究 · "+esc([...new Set(t.research)].join("、"))+"</p>":""}
          ${reviewPendingResearch(t)}
          ${reviewRiskEvidence(t.risk)}
        </details></article>`}).join("");
    }
    search.oninput=()=>{view.query=search.value;view.page=0;refresh();};
    filter.onchange=()=>{view.filter=filter.value;view.page=0;refresh();};
    $("review-prev").onclick=()=>{view.page--;refresh();};
    $("review-next").onclick=()=>{view.page++;refresh();};
    refresh();
    if(Number.isFinite(view.y)){window.scrollTo(0,view.y);delete view.y;}
    $("review-content").onclick=e=>{
      const group=e.target.closest("[data-review-group]");
      if(group){
        search.value=view.query="";filter.value=group.dataset.reviewGroup;filter.onchange();
        search.scrollIntoView({block:"center"});return;
      }
      const b=e.target.closest("[data-review-stock]");
      if(!b)return;
      const item=r.rows[Number(b.dataset.reviewStock)];
      const batch=runs.find(v=>!v.catalog_only&&v.mode===r.mode&&v.trade_date===r.trade_date&&v.batch_id===r.batch_id);
      const row=batch?.rows.find(v=>v.signal_id===item.signal_id);
      if(!batch&&r.batch_ref&&runs.some(v=>v.batch_ref===r.batch_ref)){
        reviewSelection=key(r);
        $("review-count").textContent="正在读取所选原判…";
        load(false,r.batch_ref,false,null,{button:b,entity:item.entity_id,signal:item.signal_id,
          tab:item.event_hold||b.hasAttribute("data-notice-tab")?4:0});
        return;
      }
      if(row&&row.entity_id===item.entity_id&&r.trade_date===batch.trade_date&&r.batch_id===batch.batch_id){
        reviewSelection=key(r);
        openStock(batch,row,item.event_hold||b.hasAttribute("data-notice-tab")?4:0);
      }else $("review-count").textContent="未定位到同批原判，请刷新留档后复核。";
    };
  }
  // Only an explicit date, batch or original-record link pins the review.
  $("review-date").onchange=()=>{pick();reviewSelection=key(reviews[index]);};
  $("review-run").onchange=()=>{draw();reviewSelection=key(reviews[index]);};
  pick();
}
function laterOpening(open){
  if(!open)return "";
  return `<p>后续核验 · ${esc(open.date)} ${open.low_open?"低开":"开盘"} ${price(open.price)} 元
    · 相对适用前收 ${price(open.prior)} 元 ${esc(open.gap_pct)}%<br><small>${esc(open.basis)} · 留档于 ${esc(stamp(open.known_at))}</small></p>`;
}

// Research has no signal IDs, formal ranking or notification actions.
function researchChange(p){
  if(p.change==null||p.pct==null)return "缺相邻收盘";
  const sign=Number(p.change)>0?"+":"";
  return sign+Number(p.change).toFixed(2)+" 元（"+sign+esc(p.pct_display)+"%）";
}
let studyPosition={};
function observationPath(v){
  if(!v.followup)return "";
  return `<p>事后观察 · 未复权收盘变化，非可执行收益。波动为相邻变化率样本标准差，差值按同日期上证指数核对。</p>
    ${v.followup.map(f=>`<p>后 ${f.bars} 根　${esc(f.end||"")} · ${esc(f.state)}
      ${f.change==null?"":" · 个股 "+esc(f.change)+"%"}
      ${f.difference==null?"":" · 上证 "+esc(f.benchmark)+"% · 差 "+esc(f.difference)+" 个百分点"}
      ${f.volatility==null?"":" · 波动 "+esc(f.volatility)+"%"}</p>`).join("")}`;
}
function featureEvidence(result){
  if(!result)return "";
  const technical={
    "TA_AVGPRICE": "均价",
    "TA_MEDPRICE": "中间价",
    "TA_TYPPRICE": "典型价",
    "TA_WCLPRICE": "加权收盘",
    "TA_TRANGE": "真实波幅",
    "TA_MOM": "动量",
    "TA_ROC": "百分比变化",
    "TA_ROCP": "比例变化",
    "TA_ROCR": "价格比",
    "TA_ROCR100": "价格比乘百",
    "TA_SMA": "简单均线",
    "TA_WMA": "加权均线",
    "TA_VAR": "方差",
    "TA_STDDEV": "标准差",
    "TA_LINEARREG": "线性拟合",
    "TA_LINEARREG_SLOPE": "斜率",
    "TA_LINEARREG_INTERCEPT": "截距",
    "TA_MIDPOINT": "收盘中点",
    "TA_MIDPRICE": "高低中点",
    "TA_EMA": "指数均线",
    "TA_DEMA": "双重指数均线",
    "TA_TEMA": "三重指数均线",
    "TA_KAMA": "自适应均线",
    "TA_MACD": "快慢差／信号／柱",
    "TA_RSI": "相对强弱",
    "TA_ADX": "平均趋向",
    "TA_ATR": "真实波幅均值",
    "TA_NATR": "归一波幅",
    "TA_BBANDS": "布林上／中／下轨",
    "TA_CCI": "顺势指标",
    "TA_MFI": "资金流量指标",
    "TA_OBV": "能量潮",
    "TA_AD": "累积派发",
    "TA_ADOSC": "累积派发振荡",
    "TA_BOP": "力量平衡",
    "TA_WILLR": "威廉指标",
    "TA_CMO": "钱德动量",
    "TA_PPO": "百分比振荡",
    "TA_AROON": "阿隆下行／上行",
    "TA_AROONOSC": "阿隆振荡",
    "TA_STOCH": "慢速K／D",
    "TA_STOCHF": "快速K／D",
    "TA_CORREL": "高低相关",
    "TA_BETA": "低价对高价贝塔",
    "TA_TSF": "趋势外推",
    "TA_CDLDOJI": "十字线",
    "TA_CDLHAMMER": "锤头",
    "TA_CDLENGULFING": "吞没",
    "TA_CDLMORNINGSTAR": "晨星",
    "TA_CDLSHOOTINGSTAR": "流星"
  };
  const readings=x=>[x].flat().map(v=>Number(v).toPrecision(6)).join(" ／ ");
  const labels={KMID:"实体／开盘",KLEN:"振幅／开盘",KMID2:"实体占比",KUP:"上影／开盘",KUP2:"上影占比",
    KLOW:"下影／开盘",KLOW2:"下影占比",KSFT:"收盘偏位／开盘",KSFT2:"收盘偏位占比",
    OPEN0:"开收比",HIGH0:"高收比",LOW0:"低收比",VWAP0:"均价收盘比"};
  const rolling={ROC:"前收与末收比",MA:"均价收盘比",STD:"收盘离散度",BETA:"归一斜率",RSQR:"拟合优度",
    RESI:"归一残差",MAX:"最高价收盘比",MIN:"最低价收盘比",QTLU:"上分位比",QTLD:"下分位比",
    RANK:"收盘百分位",RSV:"区间位置",IMAX:"最高位置",IMIN:"最低位置",IMXD:"高低位置差",
    CORR:"价与对数量相关",CORD:"价量变化相关",CNTP:"收涨频率",CNTN:"收跌频率",CNTD:"涨跌频差",
    SUMP:"上涨幅度占比",SUMN:"下跌幅度占比",SUMD:"涨跌幅度差占比",VMA:"均量与末量比",
    VSTD:"量离散度",WVMA:"量加权波动离散度",VSUMP:"放量占比",VSUMN:"缩量占比",VSUMD:"放缩量差占比"};
  const value=k=>result.values[k]==null?"缺证":Number(result.values[k]).toPrecision(5);
  const windows=[5,10,20,30,60];
  return `<details class="check"><summary>短线研究 · 原日线分项 ${result.components?.length||0} 条</summary>
    <p>仅核未复权历史量价。适用限价、权益变化和原判时点待核，不推断整套战法入选。箱体分项需前 20 根振幅大于零且不超过 12%。</p>
    ${(result.components||[]).map(t=>`<p>${t.key.startsWith("28:")?"箱体震荡 · ":""}${esc(t.name)} · <b>${t.result===true?"满足":t.result===false?"未满足":t.result==null?"缺证":esc(t.result)}</b><br>${esc(t.note)}</p>`).join("")||"历史窗口或量价条件不足"}</details>
    <details class="check"><summary>量价研究 · 可算 ${Object.keys(result.values).length} / 158 个特征位</summary>
    <p>参考 Qlib Alpha158 · 版本 ${esc(result.version.slice(0,12))}。本机未复权日线末段 ${result.length} 根，完整窗口计算。
    缺成交均价原件、窗口不足或相关性无定义时留缺。多窗口同族，不计入策略命中、评分或推送。</p>
    <p>${Object.entries(labels).map(([k,name])=>name+" "+value(k)).join("　")}</p>
    <details><summary>公开公式独立对照 · ${Object.keys(result.comparisons||{}).length} 个有值</summary>
    <p>WQ 为世界量化公式编号，GT 为国君公式编号，TA 为技术指标。动量和变化率取 10 日，均价、离散度、线性回归与中点取 20 日。
    同义项如 WQ6 与 GT139 只用于交叉核对。缺数不填补，未验证盈利或正式资格。</p>
    <p>技术函数中有值 ${Object.keys(technical).filter(k=>result.comparisons?.[k]!=null).length}/50。最多取 61 根，递推值受起点影响。指数均线和布林取 20，波幅与强弱取 14，快慢差取 12、26、9。形态正负为形态编码。</p>
    ${Object.entries(result.comparisons||{}).map(([name,x])=>`<p>${esc(technical[name]||"")} ${esc(name)} · ${readings(x)}</p>`).join("")}</details>
    ${windows.map(n=>`<details><summary>${n} 日窗口</summary>${Object.entries(rolling).map(([k,name])=>
      `<p>${name}（${k+n}） · ${value(k+n)}</p>`).join("")}</details>`).join("")}</details>`;
}
function renderHistoryResearch(area,data){
  $("mode").textContent="仅研究";
  if(!data||data.error||data.mode!=="current_research"){
    $("caption").textContent=data?.error?"历史研究原件校验失败，请核对本机清单。":"本次工作台未载入历史研究清单。";
    return;
  }
  if(studyPosition.batch!==data.batch)studyPosition={batch:data.batch,query:"",window:0};
  const rows=[...data.rows].sort((a,b)=>Number(b.state==="命中")-Number(a.state==="命中"));
  const summary=data.day+" · "+rows.length+" 只 · "+rows.filter(r=>r.state==="命中").length+" 只形态命中";
  $("caption").textContent=summary+" · 复算于 "+stamp(data.created)+"（北京）";
  const title=r=>esc(r.name||"简称缺失")+"　"+esc(r.entity.slice(-6)+"."+r.entity.slice(0,2));
  const rules=list=>list.map(t=>`<details class="check" ${t.hit?"open":""}><summary>${t.hit==null?"缺证":t.hit?"命中":"未达"} · ${esc(t.name)}</summary>
    <p>${esc(t.reasons.join(" · "))}</p></details>`).join("");
  const note='<p class="warning">当前复算，仅供历史研究。无当日原判，不生成实时信号。适用前收、权益变动及交易日连续性未核，涨跌按相邻未复权收盘计算。</p>';
  const evidence=`<details class="check"><summary>批次 ${esc(data.batch)} · 原件证据</summary>${data.sources.map(s=>
    `<p>${esc(s.source)} · ${s.received?"实收 "+esc(stamp(s.received))+"（北京）":"实收时间缺失"} ${esc(s.error||"")}<br>SHA-256　${esc(s.sha256)}</p>`).join("")}</details>`;
  function group(label,items){
    const known=items.filter(x=>x.hit!=null),hits=known.filter(x=>x.hit);
    return `<details class="check study-group"><summary>${label} · 可判 ${known.length}/${items.length} · 命中 ${hits.length}</summary>
      ${rules([...hits,...known.filter(x=>!x.hit),...items.filter(x=>x.hit==null)])}</details>`;
  }
  function poolEvidence(checks){
    return Object.entries(checks||{}).map(([pool,items])=>group(esc(pool)+"分项",items)).join("");
  }
  function familyEvidence(study){
    return study.families.map(f=>`<p><b>${esc(f.name)}</b> ${esc(f.observed.join("、").replace(/\d+\.\d{6,}/g,x=>Number(x).toFixed(4)))}<br>缺少 ${esc(f.missing.join("、"))}</p>`).join("");
  }
  function list(){
    studyPosition.entity=null;
    area.innerHTML=`<section class="panel data-panel current-study"><h2>形态筛选 · 同花顺扶摇</h2>${note}
      <p>按已观测日线复算五项形态，任一命中即列出。点击股票查看日 K、风险与逐日依据。</p>
      <label>搜索股票 <input type="search" id="study-search" placeholder="名称或代码"></label>
      <p id="study-count" role="status"></p>
      ${rows.map((r,i)=>`<button class="study-stock" data-stock="${i}"><strong>${title(r)}</strong>
        <span>${esc(r.last.trade_date)} · 收 ${esc(r.last.close_cny_unadjusted??"缺失")} 元<br>${researchChange(r.points.at(-1))}</span>
        <span>${esc(r.state==="命中"?r.hits.join("、"):r.state)} ›</span></button>`).join("")}${evidence}</section>`;
    const input=$("study-search"),buttons=area.querySelectorAll("[data-stock]");
    buttons.forEach(b=>b.onclick=()=>detail(Number(b.dataset.stock)));
    input.value=studyPosition.query;
    input.oninput=()=>{
      studyPosition.query=input.value;
      const normalize=s=>s.toUpperCase().replace(/\s/g,"");
      let count=0;
      buttons.forEach((b,i)=>{
        const r=rows[i],key=normalize(input.value);
        b.hidden=![r.name||"",r.entity,r.entity.slice(-6)+"."+r.entity.slice(0,2)].some(s=>normalize(s).includes(key));
        if(!b.hidden)count++;
      });
      $("study-count").textContent=count?"显示 "+count+" 只":"本批未找到匹配股票";
    };
    input.oninput();
  }
  function detail(i){
    const r=rows[i];
    studyPosition.entity=r.entity;
    area.innerHTML=`<section class="panel data-panel current-study"><button id="study-back">← 返回${studyPosition.from?pages[studyPosition.from][0]:"研究列表"}</button>
      <h2>${title(r)} · ${esc(r.state)}</h2><p>${esc(r.start)} 至 ${esc(r.last.trade_date)} · ${r.count} 根 · ${esc(data.batch)}</p>
      <p><b>历史收盘 ${esc(r.last.close_cny_unadjusted??"缺证")} 元</b>　相邻未复权变化 ${researchChange(r.points.at(-1))}</p>
      <button id="study-star" disabled>读取研究自选…</button>
      <p>当前复算 · 缺当日原判、正式失效位及消息催化证据。</p>
      ${note}<label>日 K 范围 <select id="study-window"><option value="0">全部观测</option><option value="20">最近 20 根</option><option value="60">最近 60 根</option></select></label><div id="study-chart"></div>
      <h3>风险与数据核对</h3><p>通达信行业样本 · ${esc(r.industry?.name||"缺证")} · 归属时点未核</p><p>距近 20 根最高价回撤 ${r.metrics["近20根高点回撤%"]==null?"缺证":esc(r.metrics["近20根高点回撤%"])+"%"} · 通达信对照　${esc(r.comparison)}</p>
      <p>${r.extra?`通达信同日显示值 · 流通市值 ${receiptMoney(r.extra.float_cap_cny/1e8)} 亿元 · 总市值 ${receiptMoney(r.extra.total_cap_cny/1e8)} 亿元 · 换手率 ${esc(r.extra.turnover_pct)}%，只用于末日分项。`:"市值与换手缺证"}</p>
      <p class="warning">${esc(r.risks.join(" · "))} 独立名册与核价、盘后分项、资金、市场及板块风险、公告覆盖待核。正式评分缺失，不能判为安全。</p>
      ${featureEvidence(r.diagnostics)}
      <h3>末日形态依据</h3>${rules(r.rules)}
      <h3>末日研究规则与战法</h3><p>以${data.local?"通达信本机日线（金额近似，不含盘后固定价格交易）":"扶摇原报量价"}计算，仅限当前观察窗口。以下结果不改变上方五项形态判断。</p>
      ${group("研究规则",r.study.rules)}${group("战法模板",r.study.plays)}
      <details class="check"><summary>五大策略族 · 可计算分项与缺证</summary>
      <p>按原报股数与金额试算，量额范围待核，不计算正式组合分。</p>
      ${familyEvidence(r.study)}</details>
      <details class="check"><summary>扩展因子 · 缺原始评分</summary>${esc(data.missing_extensions.join("、"))}</details>
      <details class="check"><summary>22 池 · 未执行正式入池</summary><p>缺点时名册、正式原判或相应盘中依据。各池范围如下。</p>${poolEvidence(r.pool_checks)}
      ${Object.entries(data.pool_requirements).map(([n,t])=>`<p>${esc(n)} · ${esc(t)}</p>`).join("")}</details>
      <h3>同批逐日复盘</h3>
      ${r.validation?`<details class="check"><summary>样本质量 · 仅供研究，未通过样本外验证</summary>
      <p>本股已对齐上证的起点按日期计数，首尾共用一天也剔除。不同股票的同日窗口不能相加。</p>
      ${r.validation.windows.map(w=>`<p>后 ${esc(w.bars)} 根 · ${esc(w.dates)} 个起点日 · ${esc(w.disjoint)} 个不重叠窗口</p>`).join("")}
      <p>公开对照按已知同义式合并后剩 ${esc(r.validation.unique)} 项。WQ6 与 GT139、WQ23 与 GT38、GT126 与 TA_TYPPRICE 分别合并。十日 ROC、ROCP、ROCR 和 ROCR100 仅为同一价格比的不同表达，按一项计。相关性不证明有效。</p>
      <p>历史留档已查看，缺未见留出段、点时名册、退市停牌、复权、成交限制及同口径费用。相对原策略净增益与稳定性未判定。</p></details>`:""}<p>仅使用截至所列日期的观测。后一根涨跌仅作对照，末日后续缺失。</p>
      ${r.review.map(v=>`<details class="check study-day"><summary>${esc(v.day)} · ${esc(v.hits.join("、")||(v.known===5?"未命中":"缺证"))} → ${esc(v.next_day)}　${v.change==null?"缺失":esc(v.change)+"%"}</summary>${observationPath(v)}${rules(v.rules)}
        <p>当日收盘距近 20 根最高价回撤 ${v.drawdown==null?"缺证":esc(v.drawdown)+"%"} · 正式风险待核</p>
        <details class="check"><summary>当日选股池分项 · 未判入池</summary>${poolEvidence(v.pool_checks)}</details>
        ${v.study?`<details class="check"><summary>当日五大策略族分项</summary>${familyEvidence(v.study)}</details>`:""}
        ${v.study?group("当日研究规则",v.study.rules)+group("当日战法",v.study.plays):""}</details>`).join("")}
      ${evidence}<button id="study-return">← 返回研究列表</button></section>`;
    detailWatch($("study-star"),r.entity.slice(-6)+"."+r.entity.slice(0,2));
    $("study-back").onclick=()=>{
      if(studyPosition.from){receiptReturn=studyPosition.selection;navigate(studyPosition.from);return;}
      $("study-return").click();
    };
    $("study-return").onclick=()=>{
      if(data.local){studyPosition={};navigate("research");return;}
      delete studyPosition.from;
      list();
      area.querySelectorAll("[data-stock]")[i].focus();
    };
    const range=$("study-window");
    range.value=String(studyPosition.window);
    range.onchange=()=>{
    studyPosition.window=Number(range.value);
    const windowBars=r.points.slice(-studyPosition.window);
    const points=windowBars.filter(p=>p.close!=null);
    if(points.length)drawSeries({research:true,basis:"unadjusted",period:"day",points,markers:[],
      notes:points.length===windowBars.length?[]:["部分收盘价缺失，图中仅显示有价记录。"]},$("study-chart"));
    else $("study-chart").textContent="缺收盘记录";
    };
    range.onchange();
    window.scrollTo(0,0);
  }
  const index=rows.findIndex(r=>r.entity===studyPosition.entity);
  if(index<0)list();else detail(index);
}
