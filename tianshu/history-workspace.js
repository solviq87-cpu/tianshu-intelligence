"use strict";
// Private, page-lifetime data. Never append research rows to a formal batch.
let historySample;
function readHistorySample(){
  if(!historySample)historySample=apiFetch("/api/history-research",{cache:"no-store"})
    .then(r=>{if(!r.ok)throw Error();return r.json()})
    .catch(e=>{historySample=null;throw e;});
  return historySample;
}
async function historyPanel(page){
  const host=$("history-panel");
  host.hidden=true;
  host.replaceChildren();
  if(run||accessState?.state!=="paired"||
      !["overview","home","pools","market","review","lookup"].includes(page))return;
  const box=document.createElement("section");
  box.className="panel data-panel current-study sample";
  host.append(box);
  if(page==="lookup")$("workspace-view").after(host);
  else $("workspace-view").before(host);
  try{
    const data=await readHistorySample();
    if(!box.isConnected||exiting)return;
    if(!data)return;
    if(data.error||data.mode!=="current_research")throw Error();
    renderSample(box,page,data);
    host.hidden=false;
  }catch{
    if(!box.isConnected||exiting)return;
    box.textContent="历史研究暂不可读，请核对本机原件和研究清单后刷新。";
    host.hidden=false;
  }
}

function renderSample(box,page,data){
  const rows=[...data.rows].sort((a,b)=>Number(b.state==="命中")-Number(a.state==="命中"));
  const valid=rows.filter(r=>r.last.trade_date===data.day);
  const known=valid.filter(r=>r.points.at(-1).change!=null);
  const total=(key)=>rows.reduce((n,r)=>n+r[key].length,0);
  const names=items=>items.filter(t=>t.hit).map(t=>t.name).join("、");
  const label=r=>esc(r.name||"简称缺失")+" "+esc(r.entity.slice(-6));
  const risk=r=>r.metrics["近20根高点回撤%"]==null?"回撤缺证":"距近20根最高价回撤 "+esc(r.metrics["近20根高点回撤%"])+"%";
  const decision=t=>t.hit==null?"缺证":t.hit?"满足":"未达";
  function stock(r){
    const p=r.points.at(-1);
    const detail=page==="review"?r.review.length+" 条逐日复盘 · "+r.review.filter(v=>v.hits.length).length+" 条有形态命中":
      page==="home"?"研究规则："+(names(r.study.rules)||"无已知命中")+"　战法："+(names(r.study.plays)||"无已知命中"):
      r.state==="命中"?r.hits.join("、"):"五项形态 · "+r.state;
    return `<button class="study-stock" data-sample-index="${rows.indexOf(r)}">
      <span><strong>${label(r)}</strong><br>${esc(r.industry?.name||"行业待核")} · ${esc(p.time)}</span>
      <span>收盘 ${p.close==null?"缺失":price(p.close)+" 元"}<br>${researchChange(p)}</span>
      <span>${esc(detail)} ›<br><small>${risk(r)} · 风险待核</small></span></button>`;
  }
  function breakdown(key,title){
    const groups=new Map();
    for(const r of valid)for(const item of r.study[key]){
      if(!groups.has(item.name))groups.set(item.name,[]);
      groups.get(item.name).push([r,item]);
    }
    const checks=[...groups].map(([name,entries])=>{
      const count=entries.filter(([,v])=>v.hit!=null).length;
      const hit=entries.filter(([,v])=>v.hit);
      return `<details class="check sample-rule"><summary>${esc(name)} · 可判 ${count}/${valid.length} · ${hit.length?"命中 "+hit.map(([r])=>label(r)).join("、"):count?"无已知命中":"缺证"}</summary>
        ${entries.map(([r,v])=>`<p>${label(r)} · ${decision(v)} · ${esc(v.reasons.join("，"))}</p>`).join("")}</details>`;
    });
    return `<details class="check"><summary>${title} · ${groups.size} 项</summary>${checks.join("")}</details>`;
  }
  function pools(){
    const gaps={
      "量化发现":"缺完整市值硬门、适用前收及全市场换手排名",
      "全部命中":"缺完整六条件扫描和正式去重结果",
      "十四条件":"市值按同日显示值分项核对，缺四连板否决证据",
      "趋势轨道":"缺主力净额和适用前收，市值换手覆盖不全",
      "稳态上行":"缺限幅、适用前收及完整排序依据",
      "小阳线":"缺适用前收及完整市值换手覆盖",
      "异动轨迹":"缺原始时序事件",
      "洗盘观察":"仅核四种量价形态，缺板块资金排序、涨停、权益变动与连续状态",
      "重点跟踪":"缺本人跟踪与进出记录",
      "二进三":"缺二板接力判据",
      "涨停图谱":"缺当日限价与封板记录"
    };
    return Object.entries(data.pool_requirements).map(([name,requirement])=>{
      const checks=valid.map(r=>[r,r.pool_checks?.[name]||[]]).filter(([,ts])=>ts.length);
      const measured=checks.flatMap(([,ts])=>ts).filter(t=>t.hit!=null);
      return `<details class="check sample-pool"><summary>${esc(name)} · ${measured.length?"可核分项 "+measured.length+" 次，满足 "+measured.filter(t=>t.hit).length+" 次":"缺证"} · 未判入池</summary>
        <p>${esc(requirement)}${gaps[name]?" · "+esc(gaps[name]):""}</p>
        ${checks.map(([r,ts])=>`<details><summary>${label(r)} · ${names(ts)?esc(names(ts)):"无已知满足项"}</summary>
          ${ts.map(t=>`<p>${esc(t.name)} · ${decision(t)} · ${esc(t.reasons.join("，"))}</p>`).join("")}</details>`).join("")}</details>`;
    }).join("");
  }
  function industries(){
    const groups=new Map();
    for(const r of valid){
      const key=r.industry?.code||"";
      if(!groups.has(key))groups.set(key,[]);
      groups.get(key).push(r);
    }
    return `<p>按通达信留存行业分组，归属时点及取得时间待核。仅统计本批样本，不代表板块行情、热度或资金流。</p>`+
      [...groups.values()].map(rs=>{
        const changes=rs.map(r=>r.points.at(-1).change).filter(x=>x!=null).map(Number);
        return `<div class="sample-sector"><h3>${esc(rs[0].industry?.name||"行业缺证")} · ${rs.length} 只</h3>
          <p>上涨 ${changes.filter(x=>x>0).length}　持平 ${changes.filter(x=>x===0).length}　下跌 ${changes.filter(x=>x<0).length}　缺前收 ${rs.length-changes.length}</p>
          ${rs.map(stock).join("")}</div>`;
      }).join("");
  }
  const heading={overview:"多日样本与风险",home:"形态与策略依据",market:"行业样本",pools:"选股池分项",review:"同批逐日复盘",lookup:"历史搜索"}[page];
  const movements=known.map(r=>Number(r.points.at(-1).change));
  box.innerHTML=`<div class="section-head"><h2>历史研究／当前复算 · ${heading}</h2>
    <button class="text-link" data-destination="research">扶摇样本日 K 与证据 →</button></div>
    <p>${esc(data.day)} · 同花顺扶摇 · 复算于 ${esc(stamp(data.created))}（北京）</p>
    <details><summary>来源与日线实收时间（北京）</summary>
      ${data.sources.map(s=>`<p>${esc(s.source)} · ${s.received?esc(stamp(s.received)):"实收时间缺失"} ${esc(s.error||"")}</p>`).join("")}</details>
    <p class="warning">仅比较相邻未复权收盘。无当日原判，适用前收、权益变动、交易连续性及正式风险待核。非实时推荐。</p>
    <div class="sample-metrics">
      <button data-destination="market">扶摇样本 <b>${valid.length} 只</b>涨 ${movements.filter(x=>x>0).length} · 平 ${movements.filter(x=>x===0).length} · 跌 ${movements.filter(x=>x<0).length} · 缺 ${valid.length-known.length}</button>
      <button data-destination="home">形态命中 <b>${valid.filter(r=>r.state==="命中").length} 只</b>查看判断依据</button>
      <button data-destination="review">历史复盘 <b>${total("review")} 条</b>共 ${total("points")} 根日线</button>
    </div>
    ${page==="market"?industries():page==="pools"?
      '<p>按多日样本逐股核对。各池可共享同一条件，次数不可相加。市值和换手按可用末日显示值核对，缺限幅和原判等凭据，未执行正式排名或入池。</p>'+pools():
      rows.map(stock).join("")}
    ${page==="home"||page==="pools"?breakdown("rules","研究规则")+breakdown("plays","战法模板")+
      `<details class="check"><summary>扩展因子 · ${data.missing_extensions.length} 项缺原始评分</summary>${data.missing_extensions.map(n=>`<p>${esc(n)} · 缺同日评分及来源</p>`).join("")}</details>`:""}
    <details class="check"><summary>风险核对 · 价格、成交量额与缺证</summary>
      <p>缺正式核价、市场与板块风险、资金、新闻公告覆盖，不能据此判为安全。</p>
      ${rows.map(r=>`<p>${label(r)} · ${risk(r)} · 通达信 ${esc(r.comparison)} ${esc(r.risks.join("、"))}</p>`).join("")}</details>`;
  box.querySelectorAll("[data-destination]").forEach(b=>b.onclick=()=>navigate(b.dataset.destination));
  box.querySelectorAll("[data-sample-index]").forEach(b=>b.onclick=()=>{
    studyPosition={batch:data.batch,query:"",window:0,entity:rows[Number(b.dataset.sampleIndex)].entity,from:page};
    navigate("research");
  });
  if(page==="lookup"){
    const field=$("query");
    function filterSample(){
      const q=field.value.toUpperCase().replace(/\s/g,"");
      let count=0;
      box.querySelectorAll("[data-sample-index]").forEach(b=>{
        const r=rows[Number(b.dataset.sampleIndex)];
        b.hidden=![r.name,r.entity,r.industry?.name,r.entity.slice(-6)+"."+r.entity.slice(0,2)]
          .some(v=>v&&v.toUpperCase().replace(/\s/g,"").includes(q));
        if(!b.hidden)count++;
      });
      status.textContent=count?"历史匹配 "+count+" 只":"历史样本无匹配";
    }
    const status=document.createElement("p");
    box.querySelector(".sample-metrics").after(status);
    field.addEventListener("input",filterSample);
    filterSample();
  }
}
