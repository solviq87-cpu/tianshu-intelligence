"use strict";
const shadowActions={shadow_approve:"本人批准",shadow_reject:"本人拒绝",shadow_rollback:"本人回退"};
function stabilitySummary(label,stats){
  if(!stats)return '<div class="check"><b>'+label+'</b><p>尚无独立复验报告</p></div>';
  return `<div class="check"><b>${label}</b>
    <p>净增益 ${researchPct(stats.gain_pct)}　压力净增益 ${researchPct(stats.stress_gain_pct)}</p>
    <p>正增益窗口 ${stats.positive_folds} / ${stats.valid_folds}　最低 ${researchPct(stats.min_gain_pct)}　最高 ${researchPct(stats.max_gain_pct)}</p></div>`;
}
function renderShadows(area,entries){
  $("mode").textContent="独立观察";
  $("caption").textContent="只计建档后的实际日线 · 原判不改写 · 本机终端单独确认审批";
  const intro=`<section class="panel data-panel"><div class="section-head"><h2>版本登记</h2>
    <small>${entries.some(e=>e.active)?"已有本人批准的登记版本":"暂无批准生效的登记版本"}</small></div>
    <p class="muted">候选从学习报告的已知因子建立。60 个交易日只约束晋级，历史回放和等待天数不计入。审批结果不自动修改正式权重、发布或发送。</p>
    <button class="text-link" id="to-study">查看学习日报 →</button></section>`;
  area.innerHTML=intro+entries.map((item,i)=>`<section class="panel data-panel study">
    <div class="section-head"><h2>${esc(item.group)} · ${esc(item.name)}</h2>
    <span class="badge ${item.active?"eligible":item.ready?"observe":"no_match"}">${item.active?"当前批准版本":esc(item.state)}</span></div>
    <small>建档 ${esc(stamp(item.created_at))}　原规则 ${esc(item.version)}　持有 ${item.horizon} 个交易日</small>
    <p class="check">实际记录 ${item.days} 日 · 复验覆盖 ${item.verified_days} 日 · 晋级至少需要 60 个交易日</p>
    <div class="personal-grid">${stabilitySummary("原研究",item.initial)}${stabilitySummary("独立前向复验",item.forward)}</div>
    ${item.failures.length?`<p class="check">${esc(item.failures.join(" · "))}</p>`:""}
    <div class="periods"><button data-study="${i}">原研究依据</button>
    ${item.verification_id?`<button data-verify="${i}">复验依据</button>`:""}</div>
    ${item.observations.length?`<details><summary>逐日观察 · ${esc(item.first_date)} 至 ${esc(item.last_date)}</summary>
      ${item.observations.map(d=>`<p>${esc(d.trade_date)}　原入选 ${d.eligible} / ${d.total}　因子命中 ${d.hits||!d.unknown?d.hits:"待核"}　缺证 ${d.unknown}</p>`).join("")}</details>`:""}
    ${item.decisions.map(d=>`<p>${shadowActions[d.action]} · ${esc(stamp(d.at))}</p>`).join("")}
  </section>`).join("");
  area.onclick=e=>{
    const node=e.target.closest("button");
    if(!node)return;
    if(node.id==="to-study"){navigate("learning");return;}
    const {study,verify}=node.dataset,item=entries[Number(study??verify)];
    if(!item)return;
    studyChoice=study==null?item.verification_id:item.report_id;
    factorChoice=item.group+" · "+item.name;
    labelChoice=null;
    preferredHorizon=item.horizon;
    navigate("learning");
  };
}
