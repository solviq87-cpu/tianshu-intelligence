"use strict";
let reviewSelection;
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
      (s.conflicts.includes(r.entity_id)?"梯队冲突待核":esc(r.role))).join("　");
    return `<details class="check"><summary>${esc(s.name)} · ${state(s)}</summary>
      <p>${esc(s.leadership_basis)} · 覆盖 ${s.count} / ${s.size} 只</p>
      <p>同组上涨占比 ${pct(s.breadth_pct)} · 相对市场 ${s.relative_pct==null?"待核":esc(s.relative_pct)+" 个百分点"}</p>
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
function renderReview(area,reviews){
  if(!reviews.length){
    $("caption").textContent="没有可查的收盘留档。";
    area.replaceChildren();
    return;
  }
  $("caption").textContent="按收盘时点冻结 · 后续变化单列 · 计划仅供复核";
  const key=r=>JSON.stringify([r.trade_date,r.mode,r.batch_id]);
  let index=reviews.findIndex(r=>key(r)===reviewSelection);
  if(index<0){index=0;reviewSelection=undefined;}
  const days=[...new Set(reviews.map(r=>r.trade_date))];
  area.innerHTML=`<section class="panel data-panel review-picker">
    <label>交易日<select id="review-date" aria-label="复盘交易日"></select></label>
    <label>收盘记录<select id="review-run" aria-label="复盘批次"></select></label>
    <span class="muted" id="freeze-state"></span></section><div id="review-content"></div>`;
  $("review-date").replaceChildren(...days.map(day=>new Option(day,day)));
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
    const readOnly=r.mode!=="daily"||r.expired;
    $("mode").textContent=mode(r);
    $("freeze-state").textContent=r.state+(r.captured_at?" · 记录于 "+stamp(r.captured_at):"");
    const metric=(k,v,t)=>`<div><small>${k}</small><strong>${v}</strong><small>${t}</small></div>`;
    const total=c.total, stockNames=new Map(r.rows.map(t=>[t.entity_id,t.name]));
    const blocks=r.rows.filter(t=>t.event_hold).length;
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
        ${m?`<p>本批上涨 ${m.up} · 下跌 ${m.down} · 平盘 ${m.flat}</p>
        <p>市场情绪 ${r.sentiment===null?"缺证":esc(r.sentiment)+" 分"} · ${r.breadth?"全市场合格覆盖 "+r.breadth.qualified_observed+" / "+r.breadth.universe_size:"未提供全市场分母"}</p>
        ${regimeFacts(r.regime)}
        ${frozenMarket(r.linkage,stockNames)}
        ${r.indexes.map(i=>`<p>${esc(i.name)}　${esc(i.pct)}%</p>`).join("")}
        <details><summary>板块表现 · ${m.sectors.length} 个</summary>
        ${m.sectors.map(s=>`<p>${esc(s.name)} · 本批等权 ${esc(s.mean_pct)}% · ${s.count} / ${s.size??"分母未知"}</p>`).join("")}</details>`:"无原始盘面复盘"}
        <p class="muted">${r.session_at?"盘中批次 "+esc(clock(r.session_at))+" · 回包失败 "+r.session_failures+" 条":"无同批盘中证据"}</p>
        ${r.ladder.length?r.ladder.map(l=>`<p>已核 ${l.streak} 板　${esc(l.members.map(id=>stockNames.get(id)).join("、"))}</p>`).join(""):"<p>未取得收盘封板梯队证据</p>"}
      </section>
      <section class="panel data-panel"><div class="section-head"><h2>次日复核</h2>
        <small>${readOnly?"只读留档":"原计划"}</small></div>
        <h3>${next}</h3>
        <p>${!r.next_date?"尚缺当时可知的下一交易日，未生成名单。":c.candidates?
          "原计划列入复核 "+c.candidates+" 只，次日仍须重新核实风险。":c.applicable_missing?"资料不足，暂无确认复核对象。":"原计划中无可复核对象。"}</p>
        <p>${blocks?"后续有 "+blocks+" 只出现风险或待核事项，原计划暂停适用。":""}</p>
        ${r.next_source?`<small>${esc(r.next_source)} · 源 ${esc(stamp(r.next_source_time))} · 已知 ${esc(stamp(r.next_known_at))}</small>`:""}
        <p class="muted">未使用次日开盘价，不推算可成交价。</p>
      </section></div>
      <section class="panel data-panel"><div class="section-head"><h2>逐股复盘</h2><small>保留当时入选与未入选原因</small></div>
      ${r.rows.map((t,i)=>`<article class="check">
        <div class="section-head"><button class="text-link" data-review-stock="${i}">${esc(t.name||code(t))}　${esc(code(t))} →</button>
          <span>原判 ${t.price?price(t.price)+" 元":"价缺失"}　${badge(t.status)}</span></div>
        <p>${esc(t.reasons.join(" · "))}</p>
        ${t.sector_warnings?.length?"<p>板块联动风险 · "+esc(t.sector_warnings.join(" · "))+"</p>":""}
        ${(t.screens||[]).map(s=>`<p>${esc(s.name)} · ${esc(s.phase)}　首次 ${esc(clock(s.first_at))}
          按 ${price(s.first_price)} 元筛出 · ${esc(s.state)}。收盘原判单独核对。</p>`).join("")}
        ${(t.intraday_signals||[]).map(s=>`<p>盘中信号 ${esc(s.signal_id.slice(0,10))} · 第 ${s.version} 版 · ${esc(s.state)}
          <br>原判 ${esc(clock(s.first_at))} · ${price(s.first_price)} 元 · 低于 ${price(s.invalid_below_cny)} 元失效
          <br>${esc(s.reasons.join(" · "))}</p>`).join("")}
        <p>原计划 · ${esc(t.plan)}${t.event_hold?" · 后续风险待复核，暂停适用":""}</p>
        <details><summary>当日依据与风险</summary>
          ${(t.screens||[]).map(s=>`<p>${esc(s.name)} · 原第 ${s.first_rank} 名 · ${esc(s.first_reasons.join(" · "))}</p>`).join("")}
          <p>竞价指示 ${t.indicative?price(t.indicative)+" 元":"缺证"} · 撮合 ${t.matched?price(t.matched)+" 元":"缺证"} · 收盘封板 ${t.streak?t.streak+" 板":"未确认"}</p>
          ${t.hits.length?"<p>原日线命中 · "+esc(t.hits.join("、"))+"</p>":""}
          ${t.research.length?"<p>独立研究 · "+esc(t.research.join("、"))+"</p>":""}
          ${t.risk.map(([k,,why])=>`<p>${esc(k)} · ${esc(why)}</p>`).join("")}
        </details></article>`).join("")}</section>`;
    $("review-content").onclick=e=>{
      const b=e.target.closest("[data-review-stock]");
      if(!b)return;
      const item=r.rows[Number(b.dataset.reviewStock)];
      const [batch,row]=locateSignal(r.mode,item.signal_id);
      if(row&&row.entity_id===item.entity_id&&r.batch_id===batch.batch_id)openStock(batch,row,item.event_hold?4:0);
    };
  }
  // Only an explicit date, batch or original-record link pins the review.
  $("review-date").onchange=()=>{pick();reviewSelection=key(reviews[index]);};
  $("review-run").onchange=()=>{draw();reviewSelection=key(reviews[index]);};
  pick();
}
