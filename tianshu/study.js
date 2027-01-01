"use strict";
let studyChoice, labelChoice, factorChoice, preferredHorizon;
const maturity={mature:"已成熟",pending:"待成熟",unknown:"缺少证据"};
const executionLabel={simulated:"可模拟",not_selected:"原判未选",blocked:"不可执行",pending:"待成熟",unknown:"无法核实"};
const researchPct=value=>value==null?"—":signed(value);
const studyNumber=new Intl.NumberFormat("zh-CN",{maximumSignificantDigits:4,signDisplay:"exceptZero"});
const studyPoints=value=>value==null?"—":studyNumber.format(value)+" 个百分点";
const rankIC=value=>value==null?"—":studyNumber.format(value);
const studyQuote=value=>value==null?"缺证":price(value)+" 元";
const originalGroups=[
  ["eligible","原入选"],["no_match","规则未达"],["blocked","风险拦截"],["observe","缺证或观察"]
];
function originalSample(item,batch,row){
  return !!(row&&batch&&item.mode===batch.mode&&item.trade_date===batch.trade_date&&
    item.version===batch.version&&item.as_of===batch.as_of&&item.signal_id===row.signal_id&&
    item.snapshot_id&&item.snapshot_id===row.snapshot_id&&item.entity_id===row.entity_id&&
    item.status===(row.original_status||row.status));
}
function recordedPct(value){
  return (typeof value==="number"||typeof value==="string"&&value.trim()!=="")&&Number.isFinite(Number(value));
}
function matureChange(item){
  return item.state==="mature"&&!item.delisted&&recordedPct(item.gross_pct)?Number(item.gross_pct):null;
}
function originalReasons(labels,day,mode){
  const index=new Map();
  for(const batch of runs){
    if(batch.mode!==mode||batch.trade_date!==day.trade_date||batch.version!==day.version)continue;
    for(const row of batch.rows||[]){
      index.set(row.signal_id,index.has(row.signal_id)?null:[batch,row]);
    }
  }
  return labels.map(item=>{
    const pair=index.get(item.signal_id);
    if(!pair||!originalSample(item,...pair))return null;
    return [...new Set(pair[1].reasons||[])];
  });
}
function outcomeAttribution(labels,reasons){
  const groups=originalGroups.map(([status,name])=>({status,name,total:0,counts:new Map(),reasons:new Map()}));
  const increment=(counts,key)=>counts.set(key,(counts.get(key)||0)+1);
  const summary=counts=>["上涨","持平","回落","待成熟","缺证"].map(k=>k+" "+(counts.get(k)||0)).join(" · ");
  let observed=0,invalid=0,delisted=0;
  labels.forEach((item,i)=>{
    const group=groups.find(g=>g.status===item.status);
    if(!group)return;
    const change=matureChange(item);
    const key=change==null?(item.state==="pending"?"待成熟":"缺证"):change>0?"上涨":change<0?"回落":"持平";
    if(change==null&&recordedPct(item.observed_pct))observed++;
    if(item.invalidated)invalid++;
    if(item.delisted)delisted++;
    group.total++;
    increment(group.counts,key);
    for(const reason of reasons[i]?.length?reasons[i]:["原判依据待核"]){
      if(!group.reasons.has(reason))group.reasons.set(reason,new Map());
      increment(group.reasons.get(reason),key);
    }
  });
  return `<h3>原判与后续涨跌 · 共 ${labels.length} 条</h3>
    <small>按原判收盘至到期收盘的已核涨跌统计，不代表可成交收益。风险拦截和缺证股后来上涨也不说明误判。多条原因分别计数，不能相加。</small>
    ${groups.map(g=>g.total?`<details class="check"><summary>${g.name} · ${g.total} 条 · ${summary(g.counts)}</summary>
      ${[...g.reasons].map(([why,counts])=>`<p>${esc(why)}<br><small>${summary(counts)}</small></p>`).join("")}</details>`:
      `<p class="muted">${g.name} · 本组无记录</p>`).join("")}
    <p>仅可观察的涨跌 ${observed} 条，不计入成熟涨平跌。失效 ${invalid} 条，退市 ${delisted} 条，可能重叠。逐条原因见下方。</p>
    <label>查看原判 <select id="outcome-status"><option value="">全部</option>
      ${groups.map(g=>`<option value="${g.status}">${g.name}（${g.total}）</option>`).join("")}</select></label>
    <label>后验顺序 <select id="outcome-order"><option value="">原顺序</option>
      <option value="desc">成熟涨跌从高到低</option><option value="asc">成熟涨跌从低到高</option></select></label>`;
}
function studyLabel(row,i,original){
  const reasons=row.reason?`<p>${esc(row.reason)}</p>`:"";
  const lapse=row.invalidated?esc(row.invalidation_date)+" · "+esc(row.invalidation_reason):
    row.invalidated===false?"已核后续判定，未触发失效":"后续风险未核全";
  return `<article class="check">
    <div class="section-head"><button class="text-link" data-sample="${i}" ${original?"":"disabled"}>${esc(row.name||"证券名称待核")} · ${esc(code(row))} →</button>
      <span>${badge(row.status)}　${maturity[row.state]} · ${executionLabel[row.execution]}</span></div>
    <p>原判依据 · ${original?.length?esc(original.join(" · ")):original?"未留存原因":"原批次或快照待核，暂不可跳转"}</p>
    <p>原判 ${studyQuote(row.price)} · ${esc(stamp(row.as_of))}　后验涨跌 ${matureChange(row)==null?"待核":esc(row.gross_pct)+"%"}
      ${matureChange(row)==null&&recordedPct(row.observed_pct)?`（仅观察 ${esc(row.observed_pct)}%，未计入成熟统计）`:""}
      　模拟净收益 ${researchPct(row.net_pct)}　压力成本 ${researchPct(row.stress_pct)}</p>
    <p>${lapse}</p>${reasons}
    <details><summary>价格、风险与时点</summary>
    <p>次日收盘 ${esc(row.entry_date||"待定")} · ${studyQuote(row.entry_price)}
     　到期收盘 ${esc(row.exit_date||"待定")} · ${studyQuote(row.exit_price)}</p>
    <p>原判后最大不利变化 · 盘中低点 ${researchPct(row.mae_pct)}　收盘口径 ${researchPct(row.close_mae_pct)}</p>
    <small>${row.adjusted?"已核连续复权链，报价保留原价":"原价口径"} · 标签依据最晚可知 ${esc(stamp(row.known_at))}</small></details>
  </article>`;
}
function completedWindows(f){
  const c=f.completed;
  if(!c)return "";
  const result=c.gain_pct==null?"窗口不足或有失败，无法判定":
    `扣费后净增益 ${studyPoints(c.gain_pct)}，压力净增益 ${studyPoints(c.stress_gain_pct)}`;
  return `<p>截至 ${esc(c.test_end)} 的完整测试窗 · 可比 ${c.valid_folds} / ${c.windows}<br>${result}</p>
    <small>末尾尚未走完的窗口继续跟踪。此处仅供回看，整期判定和审批不变。</small>`;
}
function strategyComparison(factors){
  const strategies=factors.filter(f=>f.group==="原规则");
  if(!strategies.length)return '<p class="muted">本期没有可对照的原策略记录。</p>';
  return `<h3>原策略对照</h3>
    <small>按同一窗口和模拟成本比较。净增益为命中组减去原入选等权基线。不可判定的组保留原因，不参与比较。</small>
    ${strategies.map(f=>{
      const usable=f.state==="可比较"&&!f.failures.length;
      return `<details class="check">
        <summary>${esc(f.name)} · 整期${esc(f.state)} · ${usable?"净增益 "+studyPoints(f.gain_pct):
          f.completed?.gain_pct!=null?"查看完整窗口":"查看原因"}</summary>
        ${completedWindows(f)}
        <p>原入选可模拟 ${f.executable} / ${f.eligible}　正增益窗口 ${f.positive_folds} / ${f.valid_folds} 个可比窗口</p>
        ${usable?`<p>各窗净增益最低 ${studyPoints(f.min_gain_pct)}，最高 ${studyPoints(f.max_gain_pct)}</p>
          <p>压力净增益 ${studyPoints(f.stress_gain_pct)}</p>`:f.failures.map(reason=>`<p>${esc(reason)}</p>`).join("")}
      </details>`;
    }).join("")}`;
}
function factorReport(f){
  return `<div class="check"><h3>${esc(f.group)} · ${esc(f.name)}　${esc(f.state)}</h3>
    <p>已知 ${f.observed} / ${f.total}　命中 ${f.hits}　原入选可模拟 ${f.executable} / ${f.eligible}</p>
    <p>样本外净增益 ${studyPoints(f.gain_pct)}　压力净增益 ${studyPoints(f.stress_gain_pct)}
    　正增益窗口 ${f.positive_folds} / ${f.valid_folds} 个可比窗口</p>
    <p>${esc(f.failures.join(" · "))}</p>${completedWindows(f)}</div>
    ${f.folds.map(w=>`<details class="check"><summary>测试 ${esc(w.test_start)} 至 ${esc(w.test_end)}　${w.failures.length?"不可判定":"净增益 "+studyPoints(w.gain_pct)}</summary>
      <p>训练 ${esc(w.train_start)} 至 ${esc(w.train_end)} · 隔离 ${w.purged} 个交易日</p>
      <p>训练命中 ${w.train_hits} / ${w.train_n}　测试命中 ${w.hits} / ${w.test_n}　迟到标签 ${w.late}</p>
      ${w.failures.length?`<p>${esc(w.failures.join(" · "))} ${esc(w.duplicate_of||"")}</p>`:
        `<p>基线 ${researchPct(w.baseline_pct)}　命中组 ${researchPct(w.net_pct)}　剔除命中组 ${researchPct(w.without_pct)}</p>
         <p>消融差（基线减去剔除命中组后的收益）${studyPoints(w.ablation_delta_pct)}，仅作样本对照，未改组合权重。</p>
         <p>压力成本后 ${researchPct(w.stress_pct)}　压力净增益 ${studyPoints(w.stress_gain_pct)}</p>
         ${w.lower_n!=null?`<p>下调门槛 ${w.lower_n} 条 · ${researchPct(w.lower_pct)}　上调门槛 ${w.upper_n} 条 · ${researchPct(w.upper_pct)}</p>`:""}`}
    </details>`).join("")}`;
}
function studyChanges(changes){
  if(!changes)return '<p class="muted">该版本未提供样本增减依据</p>';
  if(changes.reason)return `<p class="muted">${esc(changes.reason)}</p>`;
  const removed=changes.exclusions.map(x=>
    `<p>${esc(x.trade_date)} 原判 · ${x.horizon} 日 · ${x.count} 条　${esc(x.reason)}</p>`).join("");
  return `<p>新增原判 ${changes.added_signals} 条　新成熟标签 ${changes.newly_mature} 条　转为未成熟或缺证 ${changes.no_longer_mature} 条</p>
    <p>纳入可模拟样本 ${changes.included} 条　剔除 ${changes.excluded} 条</p>
    ${removed?`<details class="check"><summary>查看剔除样本及原始说明</summary>${removed}</details>`:""}
    <small>与 ${esc(stamp(changes.previous_at).slice(0,19))} 留档（原判截至 ${esc(changes.previous_end)}）按同一版本、基线和成本比较。
    原判按信号去重，标签和模拟样本按持有期分别统计。剔除不删除原记录。</small>`;
}
function measurementStability(summary){
  if(!summary)return "";
  const describe=m=>m?`均值 ${rankIC(m.mean)}，样本标准差 ${rankIC(m.stdev)}，ICIR ${m.icir==null?"无法计算（无波动）":rankIC(m.icir)}`:
    "测试日排名无变化或成本缺证，无法计算";
  return `<details class="check"><summary>本期秩相关稳定性（ICIR） · ${summary.horizon} 日持有</summary>
    ${summary.test_start?`<p>测试区间 ${esc(summary.test_start)} 至 ${esc(summary.test_end||summary.last_date)}，共 ${summary.test_days} 个交易日。
      从首日起每隔 ${summary.horizon} 个交易日取一次，取样 ${summary.sampled_days} 日，涉及 ${summary.sampled_windows} 个测试窗。</p>`:""}
    ${summary.deferred_days?`<p>末尾 ${summary.deferred_days} 个交易日的测试窗或持有期尚未结束，保留逐日记录，暂不计入稳定性。</p>`:""}
    <small>仅描述原入选样本，取不重叠持有期的秩相关均值除以样本标准差。未年化，不代表样本独立、统计显著或全市场表现。</small>
    ${summary.failures.map(reason=>`<p>${esc(reason)}</p>`).join("")}
    ${summary.measures.map(m=>`<p>${esc(m.name)}<br><small>${m.reason?esc(m.reason):
      `扣费后 · ${describe(m.net)}<br>压力成本下 · ${describe(m.stress)}`}</small></p>`).join("")}</details>`;
}
function candidateDiagnostics(report,day){
  const s=report.candidates?.find(v=>v.version===day.version&&v.horizon===day.horizon);
  const record=s?.daily.find(d=>d.trade_date===day.trade_date);
  if(!record)return "";
  return `<details class="check"><summary>收盘候选量值 · 研究观察</summary>
    <small>仅原入选可执行样本。多项比较有选择偏差，缺证显示 —。不排名择优，不转分或自动晋级。</small>
    ${record.coverage.map(c=>`<p>${esc(c.name)} · 有值 ${c.measured} / ${day.total}，可模拟 ${c.executable}
       · 扣费后秩相关 ${rankIC(c.rank_ic)}，压力成本下 ${rankIC(c.stress_rank_ic)}</p>`).join("")}
    ${day.trade_date===s.last_date?`${measurementStability(s)}
      <p>市场按不重叠日期与原入选等权收益比较，每日只计一次。仅报告跨日秩相关。</p>
      ${s.failures.length||s.market_missing?`<p>${esc(s.market_missing||"测试窗证据不足")}</p>`:""}
      ${s.market.map(m=>`<p>${esc(m.name)} · 扣费后 ${rankIC(m.net)}，压力成本下 ${rankIC(m.stress)}</p>`).join("")}`:""}
    </details>`;
}
function studySummary(factors,candidates,day){
  const groups=["本期可观察","增益不稳定或未超过基线","被重复证据阻断","缺证或未成熟"].map(title=>({title,items:[]}));
  for(const f of factors){
    const reasons=f.failures;
    let group,why;
    if(reasons.length||f.state!=="可比较"||!f.valid_folds||f.gain_pct==null||f.stress_gain_pct==null){
      group=reasons.includes("训练窗相关性去重")?2:3;
      why=esc(reasons.join(" · ")||"缺完整可比窗口或压力净增益");
    }else{
      group=f.positive_folds<f.valid_folds||Number(f.gain_pct)<=0||Number(f.stress_gain_pct)<=0?1:0;
      why=`正增益窗口 ${f.positive_folds} / ${f.valid_folds} · 净增益 ${studyPoints(f.gain_pct)} · 压力净增益 ${studyPoints(f.stress_gain_pct)}`;
    }
    groups[group].items.push(`<p>${esc(f.group)} · ${esc(f.name)}<br><small>${why}</small></p>`);
  }
  const s=candidates?.find(v=>v.version===day.version&&v.horizon===day.horizon);
  const coverage=s?.daily.find(d=>d.trade_date===day.trade_date)?.coverage;
  let note="本期未留存收盘候选证据";
  if(s){
    const stocks=coverage?.length?`当日个股有观测值 ${coverage.filter(c=>c.measured>0).length} / ${coverage.length} 项`:"当日个股缺证";
    const market=s.market.length?`市场跨日可核对 ${s.market.filter(m=>m.net!=null&&m.stress!=null).length} / ${s.market.length} 项`:"市场跨日证据不足";
    const issues=[...s.failures,s.market_missing].filter(Boolean);
    note=[stocks,market,...issues].map(esc).join(" · ");
  }
  return `<h2>本期学习摘要</h2>
    <p>${esc(day.version)} · 持有 ${day.horizon} 日 · 整期对照，随下方原判选择切换</p>
    <small>相对原入选等权基线，按冻结窗口逐项列出。多项比较可能偶然为正，不据此调权或晋级。</small>
    ${factors.length?groups.map(g=>g.items.length?
      `<details class="check"><summary>${g.title} · ${g.items.length} 项</summary>${g.items.join("")}</details>`:"").join(""):
      "<p>缺证或未成熟 · 暂无可评价的因子记录</p>"}
    <p>收盘候选仅供研究 · ${esc(day.trade_date)} · ${note}</p><small>有值不代表样本完整，秩相关不能证明收益。</small>`;
}
function regimeComparison(reports,f){
  const period=reports?.find(p=>p.version===f.version&&p.horizon===f.horizon);
  if(!period)return '<p class="muted">此报告未留存大盘分层，不用今天的环境回填。</p>';
  const lines=period.groups.map(g=>{
    if(!g.total)return `<p>${esc(g.name)} · 本期无样本</p>`;
    const metric=g.factors.find(m=>m.group===f.group&&m.name===f.name);
    let detail="环境或同批证据不足，无法比较";
    if(metric){
      const result=metric.gain==null?esc(metric.failures.join(" · ")):
        `扣费后命中组 ${researchPct(metric.net)}，未命中组 ${researchPct(metric.control)}
          <br>相对基线净增益 ${studyPoints(metric.gain)}，压力净增益 ${studyPoints(metric.stress_gain)}
          <br>正增益窗口 ${metric.positive} / ${metric.valid}，最低 ${studyPoints(metric.worst)}，最高 ${studyPoints(metric.best)}
          ${Number(metric.stress_gain)<=0?" · 压力下未超过基线":metric.positive<metric.valid?" · 部分窗口未超过基线":""}`;
      detail=`测试取样 ${g.sampled_days} 日，命中 ${metric.hits}，对照 ${metric.controls}，缺证 ${metric.missing}。
        可比窗口 ${metric.valid} / ${g.folds}<br>${result}`;
    }else if(g.name!=="缺证"&&g.name!=="同日多批")detail="本环境缺该因子记录";
    return `<div class="check"><b>${esc(g.name)} · ${g.days} 个交易日 · ${g.total} 条原判</b>
      <p>原入选可模拟 ${g.executable} / ${g.eligible}，不可执行 ${g.blocked}，待成熟 ${g.pending}，缺证 ${g.unknown}，失效 ${g.invalidated}，退市 ${g.delisted}</p>
      <p>${detail}</p></div>`;
  });
  return `<details class="check"><summary>不同大盘下的表现 · ${esc(f.name)} · 持有 ${f.horizon} 日</summary>
    <p>只用当时冻结的市场环境。全期样本保留未入选与失败记录，各状态可能重叠。
    ${period.test_end?"测试窗截至 "+esc(period.test_end):"尚无可核对测试窗"}。</p>
    <small>先划分训练与测试，再按持有期固定间隔取样，不重启日期序列。按同环境原入选等权基线比较，各窗等权。
    原窗口失败或同环境样本不足则不报整组增益。取样不保证统计独立，多组比较不能作为自动调权依据。</small>
    ${lines.join("")}</details>`;
}
function showResearch(area,report){
  if(report.calendar_conflict){
    area.innerHTML='<p class="empty panel">研究日历将已留档的交易日标为休市，持有期和收益无法核实。原报告已保留，请核对日历后重新生成。</p>';
    return;
  }
  const {outcomes:o,evaluation:e,settings:s,costs}=report,c=o.counts;
  const measure=(k,v,h)=>`<div><small>${k}</small><strong>${v}</strong><small>${h}</small></div>`;
  const bps=key=>costs[key]==null?"缺证":esc(costs[key])+" 基点";
  area.innerHTML=`<div class="panel figures">
    ${measure("原判信号",o.signal_count,report.mode==="historical"?"历史回放":"日线留档")}
    ${measure("成熟标签",c.mature+" / "+c.total,"待成熟 "+c.pending+" · 缺证 "+c.unknown)}
    ${measure("原入选可模拟",c.simulated+" / "+c.eligible,"不可执行 "+c.blocked+" 条")}
    ${measure("失效标签",c.invalidated,"含退市 "+c.delisted+" 条")}</div>
    <section class="panel data-panel study" id="study-summary"></section>
    <section class="panel data-panel study"><h2>本期样本变化</h2>${studyChanges(report.changes)}</section>
    <section class="panel data-panel study">
      <div class="section-head"><h2>原判与后验</h2><label class="calendar"><select id="cohort" aria-label="原判日及持有期"></select></label></div>
      <div id="study-daily"></div><div id="outcome-attribution"></div><div id="study-labels"></div>
    </section>
    <section class="panel data-panel study">
      <div class="section-head"><h2>因子评价</h2><label class="calendar"><select id="factor" aria-label="评价因子"></select></label></div>
      <p class="muted">原判区间 ${esc(report.start_date)} 至 ${esc(report.end_date)} · 仅比较同版、同持有期的原入选等权样本</p>
      <div id="strategy-comparison"></div>
      <div id="regime-view"></div>
      <div id="factor-view"></div>
      <details class="check"><summary>冻结的研究假设</summary>
        <p>收盘判定，下一交易日收盘模拟买入，买入当日不卖出。到期按收盘价模拟卖出。每个原信号和持有期单独统计，非组合实绩。</p>
        <p>买入费用 ${bps("buy_bps")}　卖出费用 ${bps("sell_bps")}　单边滑点 ${bps("slippage_bps")}　额外压力滑点 ${bps("stress_bps")}</p>
        <p>训练 ${s.train_days} 日，测试 ${s.test_days} 日，单组至少 ${s.min_samples} 条，至少 ${s.min_folds} 个可比窗口。
           训练相关去重阈值 ${s.correlation_pct}%，门槛扰动 ±${s.shift_points} 分。</p>
      </details>
    </section>`;
  const daily=[...e.daily].reverse(), cohort=$("cohort"), factor=$("factor");
  const dayKey=d=>JSON.stringify([d.trade_date,d.horizon,d.version]);
  cohort.replaceChildren(...daily.map((d,i)=>new Option(d.trade_date+" · "+d.horizon+" 日 · 规则 "+d.version,i)));
  cohort.selectedIndex=Math.max(0,daily.findIndex(d=>preferredHorizon?d.horizon===preferredHorizon:dayKey(d)===labelChoice));
  preferredHorizon=null;
  function change(event){
    const day=daily[cohort.selectedIndex], selected=dayKey(day);
    const stability=e.measurement_stability?.find(s=>s.version===day.version&&s.horizon===day.horizon&&s.last_date===day.trade_date);
    // Automatic rendering follows the latest report. A manual selection
    // stays with its original evidence when a new study arrives.
    if(event)studyChoice=report.id;
    if(studyChoice===report.id)labelChoice=selected;
    $("study-daily").innerHTML=`<p>${esc(day.summary)}</p><p class="muted">成熟 ${day.mature} / ${day.total}，原入选可模拟 ${day.executable} / ${day.eligible}
      　等权净收益 ${researchPct(day.net_pct)}　压力情形 ${researchPct(day.stress_pct)}</p>
      ${day.measurement_coverage?`<details class="check"><summary>研究量值 · 样本覆盖${day.measurement_version?"与当日秩相关":""}</summary>
        <p>逐项列出有值样本、其中已成熟及原入选可模拟的数量。量值不计为命中。</p>
        ${day.measurement_version?`<p>秩相关（Rank IC）比较因子值与模拟收益的排名。仅描述同一时点、版本和持有期的原入选股，
          有选股偏差，不能代表全市场或证明因子有效。样本不足、原入选缺值或不可模拟、口径不同、排名无变化或成本缺证时，相应结果显示为 —。</p>`:""}
        ${day.measurement_coverage.map(c=>`<p>${esc(c.name)} · 有值 ${c.measured} / ${day.total}
          · 成熟 ${c.mature} · 可模拟 ${c.executable}
          ${day.measurement_version?`<br><small>扣费后秩相关 ${rankIC(c.rank_ic)}　压力成本下 ${rankIC(c.stress_rank_ic)}</small>`:""}</p>`).join("")}</details>`:""}
      ${measurementStability(stability)}${candidateDiagnostics(report,day)}`;
    const labels=o.rows.filter(r=>r.mode===report.mode&&dayKey(r)===selected);
    const reasons=labels.length?originalReasons(labels,day,report.mode):[];
    $("outcome-attribution").innerHTML=outcomeAttribution(labels,reasons);
    const box=$("study-labels"), status=$("outcome-status"), order=$("outcome-order");
    let limit,indices;
    const draw=()=>{box.innerHTML=(indices.slice(0,limit).map(i=>studyLabel(labels[i],i,reasons[i])).join("")||
      '<p class="muted">当前分组无记录</p>')+
      (limit<indices.length?'<button class="expand-results" id="more-labels">显示更多原判 ↓</button>':"");};
    const filter=()=>{
      limit=60;
      indices=labels.map((_,i)=>i).filter(i=>!status.value||labels[i].status===status.value);
      if(order.value)indices.sort((i,j)=>{
        const a=matureChange(labels[i]),b=matureChange(labels[j]);
        if(a==null||b==null)return Number(a==null)-Number(b==null);
        return order.value==="desc"?b-a:a-b;
      });
      draw();
    };
    status.onchange=order.onchange=filter;
    box.onclick=event=>{
      if(event.target.id==="more-labels"){limit+=60;draw();return;}
      const target=event.target.closest("[data-sample]");
      if(!target)return;
      const i=Number(target.dataset.sample),item=labels[i];
      if(!item||!reasons[i])return;
      const [batch,row]=locateSignal(item.mode,item.signal_id);
      if(originalSample(item,batch,row))openStock(batch,row);
      else $("caption").textContent="原批次未在本次读取范围内，请重新读取留档。";
    };
    filter();
    const factors=e.factors.filter(f=>f.version===day.version&&f.horizon===day.horizon);
    $("study-summary").innerHTML=studySummary(factors,report.candidates,day);
    $("strategy-comparison").innerHTML=strategyComparison(factors);
    const key=f=>f.group+" · "+f.name;
    factor.replaceChildren(...factors.map((f,i)=>new Option(key(f),i)));
    factor.selectedIndex=Math.max(0,factors.findIndex(f=>key(f)===factorChoice));
    factor.onchange=event=>{
      const f=factors[factor.selectedIndex];
      if(event){studyChoice=report.id;labelChoice=selected;}
      if(studyChoice===report.id)factorChoice=f?key(f):null;
      $("regime-view").innerHTML=f?regimeComparison(report.regimes,f):"";
      $("factor-view").innerHTML=f?factorReport(f):'<p class="muted">未留存可评价的因子证据。</p>';
    };
    factor.onchange();
  }
  cohort.onchange=change;change();
}
async function renderStudies(area,reports){
  $("mode").textContent="研究模拟";
  $("caption").textContent="只读当时判定 · 未调整正式权重 · 模拟收益不代表实际成交";
  if(!reports.length){
    area.innerHTML='<p class="empty panel">暂无学习报告。需先有原日线、获准日历、后续价格和研究设置。</p>';return;
  }
  area.innerHTML='<div class="panel data-panel review-picker"><label>报告留档<select id="study-time"></select></label><span class="muted">每份报告独立，不跨报告叠加样本</span></div><div id="study-report"></div>';
  const menu=$("study-time"), content=$("study-report");
  menu.replaceChildren(...reports.map((r,i)=>new Option(stamp(r.recorded_at).slice(0,19)+(r.mode==="historical"?" · 历史":" · 日线"),i)));
  menu.selectedIndex=Math.max(0,reports.findIndex(r=>r.id===studyChoice));
  let last;
  const page=workspaceRequest;
  menu.onchange=async event=>{
    last?.abort();
    const request=last=new AbortController();
    const stop=()=>request.abort();
    page.signal.addEventListener("abort",stop,{once:true});
    const id=reports[menu.selectedIndex].id;
    if(event){
      studyChoice=id;
      labelChoice=factorChoice=preferredHorizon=null;
    }
    content.textContent="正在核对原判与研究留档…";
    try{
      const res=await apiFetch("/api/studies?"+new URLSearchParams({report:id}),{signal:request.signal,cache:"no-store"});
      if(!res.ok)throw Error();
      const report=await res.json();
      if(request.signal.aborted||!content.isConnected)return;
      if(report?.id!==id)throw Error();
      showResearch(content,report);
    }catch{
      if(!request.signal.aborted){
        if(accessState?.heads)accessState.heads.study=null;
        content.textContent="研究报告读取失败，请核对原始证据和留档。";
      }
    }finally{page.signal.removeEventListener("abort",stop);}
  };
  await menu.onchange();
}
