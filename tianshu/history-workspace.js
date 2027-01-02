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
      r.state==="命中"?r.hits.join("、"):r.state;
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
      "量化发现":"缺流通市值硬门、适用前收及全市场换手排名",
      "全部命中":"缺完整六条件扫描和正式去重结果",
      "十四条件":"缺流通市值与四连板否决证据",
      "趋势轨道":"缺主力净额、流通市值、换手和适用前收",
      "稳态上行":"缺限幅、流通市值、适用前收及排序依据",
      "小阳线":"缺适用前收、换手与流通市值",
      "异动轨迹":"缺原始时序事件",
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
  const heading={overview:"行情与风险",home:"形态与策略依据",market:"行业样本",pools:"选股池分项",review:"同批逐日复盘",lookup:"历史搜索"}[page];
  const movements=known.map(r=>Number(r.points.at(-1).change));
  box.innerHTML=`<div class="section-head"><h2>历史研究／当前复算 · ${heading}</h2>
    <button class="text-link" data-destination="research">全部日 K 与证据 →</button></div>
    <p>${esc(data.day)} · 同花顺扶摇 · 复算于 ${esc(stamp(data.created))}（北京）</p>
    <details><summary>来源与日线实收时间（北京）</summary>
      ${data.sources.map(s=>`<p>${esc(s.source)} · ${s.received?esc(stamp(s.received)):"实收时间缺失"} ${esc(s.error||"")}</p>`).join("")}</details>
    <p class="warning">仅比较相邻未复权收盘。无当日原判，适用前收、权益变动、交易连续性及正式风险待核。非实时推荐。</p>
    <div class="sample-metrics">
      <button data-destination="market">末日样本 <b>${valid.length} 只</b>涨 ${movements.filter(x=>x>0).length} · 平 ${movements.filter(x=>x===0).length} · 跌 ${movements.filter(x=>x<0).length} · 缺 ${valid.length-known.length}</button>
      <button data-destination="home">形态命中 <b>${valid.filter(r=>r.state==="命中").length} 只</b>查看判断依据</button>
      <button data-destination="review">历史复盘 <b>${total("review")} 条</b>共 ${total("points")} 根日线</button>
    </div>
    ${page==="market"?industries():page==="pools"?
      '<p>按末日样本逐股核对。各池可共享同一条件，次数不可相加。缺市值、换手、限幅和原判等凭据，未执行正式排名或入池。</p>'+pools():
      rows.map(stock).join("")}
    ${page==="home"||page==="pools"?breakdown("rules","研究规则")+breakdown("plays","战法模板")+
      `<details class="check"><summary>扩展因子 · ${data.missing_extensions.length} 项缺原始评分</summary>${data.missing_extensions.map(n=>`<p>${esc(n)} · 缺同日评分及来源</p>`).join("")}</details>`:""}
    <details class="check"><summary>风险核对 · 价格、成交量额与缺证</summary>
      <p>缺正式核价、市场与板块风险、资金、新闻公告覆盖，不能据此判为安全。</p>
      ${rows.map(r=>`<p>${label(r)} · ${risk(r)} · 通达信 ${esc(r.comparison)} ${esc(r.risks.join("、"))}</p>`).join("")}</details>`;
  if(data.market) renderMarketPages(box,data.market,page);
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

function renderMarketPages(box,m,page){
  const host=document.createElement("section");
  box.querySelector(".section-head").after(host);
  const valid=m.rows.filter(r=>r.price_check!=null);
  const passed=valid.filter(r=>r.price_check).length;
  const groups=new Map();
  for(const r of valid){
    const label=r.industry?.name||"行业待核";
    groups.set(label,(groups.get(label)||0)+1);
  }
  host.innerHTML=`<h3>候选行情 · ${esc(m.day)} 收盘日线 · ${esc(m.source)}</h3>
    <p>${m.batches.length} 批 · 名册 ${m.rows.length} 只 · ${Object.entries(m.counts).map(([k,v])=>esc(k)+" "+v).join(" · ")}</p>
    <p>留存日线，实收时间未知。竞价量为股，显示额由万元折元。缺适用前收、停复牌核验、指数与资金，不能推算大盘涨跌。</p>
    <p>十四条件 · 股价分项满足 ${passed}/${valid.length}，未判入池。开收变化以开盘为基准，回落以日高为基准。</p>
    <label>筛选候选 <input type="search" placeholder="代码、简称、行业或状态"></label>
    <select aria-label="留存行业"><option value="">所有留存行业</option>${[...groups].sort().map(([n,c])=>`<option value="${esc(n)}">${esc(n)}（有成交 ${c}）</option>`).join("")}</select>
    <p data-count></p><div data-quotes></div>
    <button data-back>上一页</button> <button data-more>下一页</button>
    <h3>以下为多日历史样本</h3>`;
  const find=s=>host.querySelector(s), field=find("input"), industry=find("select");
  let offset=0;
  function show(){
    const q=field.value.trim().toUpperCase();
    const rows=m.rows.filter(r=>(!industry.value||industry.value===(r.industry?.name||"行业待核"))&&
      [r.entity,r.name,r.industry?.name,r.status].some(x=>x?.toUpperCase().includes(q)));
    find("[data-count]").textContent=rows.length? (offset+1)+"–"+Math.min(offset+20,rows.length)+" / "+rows.length:"无匹配";
    find("[data-quotes]").innerHTML=rows.slice(offset,offset+20).map(r=>
      `<details class="check"><summary>${esc(r.entity.slice(-6))} ${esc(r.name)} · ${esc(r.industry?.name||"行业待核")} · ${r.close==null?esc(r.status):"收 "+esc(r.close)+" 元 · 回落 "+esc(r.drawdown_pct)+"%"}</summary>
      ${r.close==null?"未参与计算":`开／高／低／收（元） ${[r.open,r.high,r.low,r.close].map(esc).join(" / ")} · ${esc(r.shares)} 股 · 约 ${esc(r.amount_display_cny)} 元 · 开收变化 ${esc(r.intraday_pct)}% · 股价分项${r.price_check?"满足":"未达"}`}</details>`).join("");
    find("[data-back]").disabled=!offset;
    find("[data-more]").disabled=offset+20>=rows.length;
  }
  field.oninput=industry.onchange=()=>{offset=0;show()};
  find("[data-back]").onclick=()=>{offset-=20;show()};
  find("[data-more]").onclick=()=>{offset+=20;show()};
  if(page==="lookup"){
    const query=$("query");
    const sync=()=>{field.value=query.value;field.oninput()};
    query.addEventListener("input",sync);
    sync();
  }
  show();
}
