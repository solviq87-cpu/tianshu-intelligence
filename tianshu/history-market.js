"use strict";
let deskJump,receiptReturn,receiptData, savingWatch=Promise.resolve();
// One-shot tab-local filter state. Never cache quotes, messages or credentials.
function restoreReceiptPage(){
  restoreReviewPage();
  restoreBriefPage();
  const key="ts-receipt-view";
  try{
    const text=sessionStorage.getItem(key);
    sessionStorage.removeItem(key);
    if(text&&performance.getEntriesByType("navigation")[0]?.type==="reload"){
      const s=JSON.parse(text);
      if(s.until===accessState.expires_at&&s.until&&Date.now()>=s.at&&Date.now()-s.at<60000&&
        ["lookup","studyHits","home","market","review","pools","tracking"].includes(s.page)&&
        Number.isSafeInteger(s.start)&&s.start>=0&&s.start%30===0&&typeof s.query==="string"&&
        typeof s.day==="string"&&/^\d{4}-\d{2}-\d{2}$/.test(s.day)){
        section=s.page;receiptReturn=s;
      }
    }
  }catch{}
  window.addEventListener("pagehide",()=>{
    try{
      sessionStorage.removeItem(key);
      if(exiting||accessState?.state!=="paired")return;
      const list=$("receipt-list");
      if(!list?.isConnected||!list.saveSelection)return;
      list.saveSelection();
      if(receiptReturn?.page===section)sessionStorage.setItem(key,JSON.stringify({
        ...receiptReturn,at:Date.now(),until:accessState.expires_at}));
    }catch{}
  });
}
async function readResearchWatch(){
  await savingWatch;
  const res=await apiFetch("/api/research-watch",{cache:"no-store"});
  if(!res.ok)throw Error();
  return res.json();
}
const receiptMoney=n=>n==null?"缺证":Number(n).toLocaleString("zh-CN",{maximumFractionDigits:2});
const receiptPrice=n=>n==null?"缺证":price(n);
function indexTrace(series){
  if(!series?.length)return "";
  const values=series.map(v=>v[1]==null?NaN:Number(v[1]));
  if(values.length<2||!values.every(n=>Number.isFinite(n)&&n>0))return "<p>收盘序列不足</p>";
  const lo=Math.min(...values),hi=Math.max(...values);
  const points=values.map((n,i)=>[200*i/(values.length-1),hi===lo?20:37-34*(n-lo)/(hi-lo)].join(",")).join(" ");
  return `<svg class="index-trace" viewBox="0 0 200 40" role="img" aria-label="历史收盘走势">
    <polyline fill="none" stroke="currentColor" stroke-width="1.5" points="${points}"/></svg>
    <small>${esc(series[0][0])} 起 · ${series.length} 个收盘点 · 独立纵轴</small>`;
}
async function receiptPanel(page){
  const host=$("receipt-panel");
  const previous=host.dataset.page===page&&host.querySelector(".receipts")?.cloneNode(true);
  host.dataset.page=page;
  host.replaceChildren();
  host.hidden=true;
  if(accessState?.state!=="paired"||(run&&!["lookup","tracking","studyHits","review","learning"].includes(page))||!["overview","market","lookup","tracking","review","learning","home","pools","studyHits"].includes(page))return;
  const box=document.createElement("section");
  box.className="panel data-panel current-study receipts";
  host.append(box);
  if(page==="lookup")$("workspace-view").after(host);
  else if(page==="home"||page==="review")$("history-panel").before(host);
  else $("history-panel").before(host);
  try{
    if(!receiptData)receiptData=apiFetch("/api/history-market",{cache:"no-store"}).then(r=>{
      if(!r.ok)throw Error();
      return r.json();
    });
    const [m,sample,prefs]=await Promise.all([page==="learning"?receiptData.catch(()=>null):receiptData,readHistorySample().catch(()=>null),
      ["overview","learning"].includes(page)?null:readResearchWatch().catch(()=>null)]);
    if(!box.isConnected||exiting)return;
    if(!m&&page!=="learning")throw Error();
    if(page!=="learning"&&m.mode!=="historical_receipts")throw Error();
    if(m?.generation&&sample?.generation&&m.generation!==sample.generation){
      historySample=receiptData=null;
      box.textContent="本机历史版本已切换，请刷新后查看同批结果。";host.hidden=false;return;
    }
    const studies=page==="learning"?sample?.rows||[]:sample?.day===m.day?sample.rows:[];
    if(page==="learning"){
      if(!studies.length&&!m?.boll&&!m?.boll_error)return;
      if(studies.length)renderHistoryOutcomes(box,studies,sample.day,m?.scan);
      box.insertAdjacentHTML("afterbegin",archiveClose(m,page));
    }else renderReceipts(box,page,m,studies,sample?.batch,prefs,sample);
    if(m?.cycle?.series?.length&&["market","review","learning","overview"].includes(page)){
      const holder=document.createElement(page==="overview"?"details":"section");
      holder.className="cycle-view";holder.dataset.cardId="cycle";
      holder.innerHTML=(page==="overview"?"<summary>短线情绪周期 · 近 20 日与历史回看 →</summary>":"")+"<div></div>";
      if(page==="overview")box.querySelector(".section-head")?.after(holder);
      else box.prepend(holder);
      const drawCycle=()=>cycleBoard(holder.querySelector("div"),{...m.cycle,generation:m.generation},true);
      if(page==="overview")holder.addEventListener("toggle",()=>{if(holder.open&&!holder.querySelector("button"))drawCycle()});
      else drawCycle();
      const outcomes=x=>`正 ${x.positive} 负 ${x.negative} · 正窗率 ${x.positive_pct==null?"待核":x.positive_pct.toFixed(1)+"%"} · 均涨／均跌幅绝对值 ${x.ratio==null?"缺双向样本":x.ratio.toFixed(2)} · 最弱 ${moodPct(x.worst)} · 样本最大回撤 ${x.sample_drawdown==null?"待核":x.sample_drawdown.toFixed(2)+"%"}`;
      if(page==="learning")holder.insertAdjacentHTML("afterbegin",`<h3>阶段之后 · 次日样本中位数</h3>
        ${m.cycle.follow.map(v=>`<p>${esc(v.phase)} · ${v.count} 日，次日中位为正 ${v.positive} 日 · 中位数的中位数 ${moodPct(v.median)}</p>`).join("")}
        ${m.cycle.relay_follow?.length?`<details><summary>按原报板高和情绪阶段查看次日收盘</summary>
          <p>仅取扶摇当日涨停专题，与未复权同名同价日线对齐。包括次日未继续上榜的证券。同日起点取均值，剔除共享端点窗口，末日不参与。原报为事后取得，不能证明当时可交易。</p>
          ${m.cycle.relay_follow.map(x=>`<p>${esc(x.phase)} · ${x.level} 板 · 同价对齐 ${x.aligned}/${x.total} · ${x.windows} 窗 · ${outcomes(x)}</p>`).join("")}
        </details>`:""}
        <details><summary>分阶段查看原研究规则与战法 · ${m.cycle.studies?.length??0} 组有成熟观察</summary>
          <p>限扶摇逐日研究，按原条件、阶段和证券去重。同日起点取均值，再按时间剔除共享端点。最弱窗口仅为相邻收盘变化，未计算交易净值回撤。</p>
          ${(m.cycle.studies||[]).map(t=>`<p>${esc(t.phase)} · ${esc(t.category)} · ${esc(t.name)} · ${t.records} 条 → ${t.count} 窗 · ${outcomes(t)}</p>`).join("")}
        </details>
        <small>各组独立，平盘计入正窗率分母。样本最大回撤按不重叠窗口均涨跌幅从 1 起依次复合，取峰值至后续低点的最大跌幅。未复权、事后样本，缺冻结原判、成交与费用，无法判定实盘胜率和扣费效果。</small>`);
    }
    if(page==="learning"&&m?.cycle?.lessons)box.insertAdjacentHTML("afterbegin",`<details class="check" data-card-id="daily-patterns"><summary>每日技术复核 · 阳线、突破与失败样本</summary>
      <p>末日名册，最近 10 个成熟交易日及末日待验。比较相邻未复权收盘，非适用前收或可成交收益。原突破沿用均线与 1.3 倍量门槛，触高未稳同量门槛，跌破前低看超过五日均量。</p>
      ${Object.entries(m.cycle.lessons).map(([name,t])=>`<p>${esc(name)} · 次收涨 ${t.up||0} 平 ${t.flat||0} 跌 ${t.down||0} · 末日待验 ${t.pending||0}</p>`).join("")}</details>`);
    if(page==="learning"&&m?.cycle?.board_lessons){
      const z=m.cycle.board_lessons;
      box.insertAdjacentHTML("afterbegin",`<details class="check" data-card-id="board-lessons"><summary>首板回踩、接力、反包与题材对照 · ${z.dates} 个专题日</summary>
        <p>扶摇涨停专题与未复权日线，按末日名册校对。价格、身份或量能未对齐 ${z.skipped} 条。次开仅与首板收盘比较，结果看当日收盘相对首板收盘，非适用前收高开率或竞价。</p>
        <p>回踩看首板后 1–3 日收跌且缩量，期间守住对应价格，下一日放量收过回踩日高点。反包仅核原报开板未封，隔日收过两日高点，量超昨日且不低于前五日均量。题材只用当日原报归因角色，不代替资金或行业成分。</p>
        ${Object.entries(z.groups).map(([label,t])=>{
          const n=(t.up||0)+(t.flat||0)+(t.down||0);
          return `<p>${esc(label)} · ${n?"后收涨 "+(t.up||0)+" 平 "+(t.flat||0)+" 跌 "+(t.down||0)+" · 非重叠时间窗 "+t.windows:"无可比成熟样本"}${t.pending?" · 待验 "+t.pending:""}${t.lost?" · 破位 "+t.lost:""}${t.failed_attempts?" · 未确认次数 "+t.failed_attempts:""}${t.immature?" · 观察未满 "+t.immature:""}${t.missing?" · 缺量 "+t.missing:""}</p>`;
        }).join("")}
        <small>除次开分组外，比较确认后的下一收盘。各组可重叠，破位与未确认次数不计为交易亏损。平台突破对照见每日技术复核。研究版一，未核成交、成本和独立留出段，不晋级。</small></details>`);
    }
    if(page==="learning")box.insertAdjacentHTML("afterbegin",bollReview(m));
    if(["overview","pools","studyHits","home","review"].includes(page))relayPanel(box,m,page!=="pools"&&page!=="studyHits");
    if(["review","learning"].includes(page))relayHistory(box,m);
    if(m?.generation)box.insertAdjacentHTML("afterbegin",`<small>历史版本 ${esc(m.generation.slice(0,12))} · ${esc(m.day)} · ${m.stale?"更新失败，保留上一版，可能过期":"本机清单版本"}</small>`);
    host.hidden=false;
  }catch{
    receiptData=null;
    if(!box.isConnected||exiting)return;
    if(previous&&!exiting&&accessState?.state==="paired"&&Date.now()<Date.parse(accessState.expires_at)
       &&section===page&&!["tracking","session"].includes(page)){
      previous.querySelectorAll("button,input,select,textarea,a").forEach(n=>n.remove());
      previous.querySelectorAll("[data-live],.desk-clock").forEach(n=>n.remove());
      box.innerHTML="<strong role='alert'>读取失败 · 上次历史快照已过期，实时提示和操作暂停</strong>";
      box.append(...previous.childNodes);
    }else box.textContent="市场回执暂不可读，请核对本机名册、行情页和摘要。";
    host.hidden=false;
  }
}
function coverage(scan,learning=false){
  if(!scan)return "";
  const items=Object.entries(scan.stats);
  return `<h3>历史研究／当前复算 · ${scan.count} 只 · ${scan.reviews} 条逐日复盘</h3>
    <p>复算于 ${esc(stamp(scan.created))}（北京）。通达信与扶摇分别按原报口径计算，未复权，缺适用前收。条件可重叠，未判正式入池。</p>
    <details class="check" ${learning?"open":""}><summary>${learning?"分项命中后的相邻收盘":"全部研究分项与可判范围"}</summary>
    ${items.map(([key,t])=>{
      const hits=(t.up||0)+(t.flat||0)+(t.down||0)+(t.missing||0);
      return `<p>${esc(key)} · ${learning?t.past?`可判 ${t.past} · 命中 ${hits} · 后一根涨 ${t.up||0} / 平 ${t.flat||0} / 跌 ${t.down||0} / 缺 ${t.missing||0}`:"当日所需字段缺证":
        t.known?`末日可判 ${t.known} · 满足 ${t.hits||0}`:"末日缺证"} </p>`;
    }).join("")}</details>`;
}
function learningQuality(samples){
  if(!samples.length)return "";
  return [1,5,10].map(n=>{
    const days=new Map();
    for(const sample of samples){
      const f=sample.followup?.find(t=>t.bars===n&&t.state==="日期已对齐");
      if(!f||!Number.isFinite(f.difference)||!f.end||f.end<=sample.day)continue;
      if(!days.has(sample.day))days.set(sample.day,{end:f.end,values:new Map()});
      const d=days.get(sample.day);
      if(d.end!==f.end||d.values.has(sample.entity))return "<p>后 "+n+" 根 · 重复证券或终点冲突，暂停对比。</p>";
      d.values.set(sample.entity,f.difference);
    }
    let last="";
    const points=[];
    for(const day of [...days.keys()].sort()){
      if(day<=last)continue;
      const d=days.get(day);
      last=d.end;
      points.push({day,end:d.end,x:[...d.values.values()].reduce((a,b)=>a+b,0)/d.values.size});
    }
    const current=points.at(-1),prior=points.at(-2);
    const status=!prior?"无法比较两期":current.x<0&&prior.x>=0?"由非负转负，复查失效风险":
      current.x<prior.x?"较前窗走弱":current.x>prior.x?"较前窗改善":"与前窗持平";
    return `<p>后 ${n} 根 · 对齐 ${days.size} 个起点日 · 严格不重叠 ${points.length} 窗 · ${status}
      ${points.slice(-2).map(v=>"<br>"+esc(v.day)+" → "+esc(v.end)+" · 同日起点等权相对上证 "+v.x.toFixed(2)+" 个百分点").join("")}</p>`;
  }).join("");
}
function renderHistoryOutcomes(box,rows,day,scan){
  const entries=rows.flatMap(r=>r.review.map(v=>({...v,entity:r.entity,name:r.name,
    conditions:Object.entries(v.pool_checks||{}).flatMap(([pool,checks])=>
      checks.map(c=>({...c,name:pool+" · "+c.name})))
  })));

  function table(key,title){
    const counts=new Map();
    for(const v of entries)for(const rule of (key==="conditions"?v.conditions:v.study?.[key]||[])){
      if(rule.hit==null)continue;
      if(!counts.has(rule.name))counts.set(rule.name,{n:0,hits:0,up:0,flat:0,down:0,missing:0,samples:[]});
      const c=counts.get(rule.name);
      c.n++;
      if(rule.hit){
        c.hits++;
        c.samples.push(v);
        c[v.change==null?"missing":v.change>0?"up":v.change<0?"down":"flat"]++;
      }
    }
    return `<h3>${title}</h3>`+[...counts].map(([name,c])=>`<details class="check"><summary>${esc(name)} · 可判 ${c.n} · 命中 ${c.hits} · 后一根上涨 ${c.up} / 平 ${c.flat} / 下跌 ${c.down} / 缺 ${c.missing}</summary>
      ${learningQuality(c.samples)}
      ${c.samples.map(v=>`<p>${esc(v.name||v.entity)} · ${esc(v.day)} → ${esc(v.next_day)} · ${v.change==null?"缺证":esc(v.change)+"%"}</p>${observationPath(v)}`).join("")||"<p>可判记录中没有命中。</p>"}</details>`).join("");
  }
  box.innerHTML=`<p>截至 ${esc(day)} · 当前复算，不能据此认定收益、漏选或因子稳定性。</p>${coverage(scan,true)}<h2>扶摇样本 · 命中后的相邻收盘</h2>
    <p>截至 ${esc(day)} · ${rows.length} 只 · ${entries.length} 条逐日复盘。只用当日及更早观测判断，下一根只核对方向。</p>
    <p class="warning">按起点日合并同股，取最早起点并排除共享端点的后续窗口。仅比较最后两个完整不重叠时间窗，未复权，未经扣费。相对上证转弱仅供复查。无原判、成交与可比全样本，无法确认漏选、净收益或因子稳定性，不调整权重。</p>
    ${table("rules","研究规则")}${table("plays","战法模板")}
    <p>选股池只核对单项条件，重叠条件分别列示，不能据此认定正式入池。</p>
    ${table("conditions","选股池分项回看")}`;
}
function archiveClose(m,page){
  const data=m?.mood, trend=data?.trend;
  if(m?.recap_error||!trend?.length||!trend.at(-1).indices)return "";
  const p=moodPct;
  function line(t,i){
    const prev=trend[i-1], direction=prev? t.breadth>prev.breadth&&t.middle>prev.middle?
      (prev.middle<0&&t.middle>=0?"样本由负转正，呈修复迹象":"上涨面扩大，中位同步走强"):
      t.breadth<prev.breadth&&t.middle<prev.middle?"上涨面与中位同步走弱":"分项未同向":"此前对照不足";
    const energy=t.volume==null?"量能缺证":t.volume>0?"成交股数增加":t.volume<0?"成交股数下降":"股数持平";
    return `<p><b>${esc(t.day)} · ${direction}</b> · ${energy} ${p(t.volume)}</p>
      <p>${t.indices.map(([k,v])=>esc(k)+" "+p(v)).join("　")||"指数缺证"}</p>
      <p>${t.count} 只连续样本，涨 ${t.up} 平 ${t.flat} 跌 ${t.down} · 中位 ${p(t.middle)} · 下十分位 ${p(t.tail)}
      · 前高组 ${t.high_count} 只，两日高点回撤中位 ${p(t.retreat)} · 两段收涨行业 ${t.sectors?t.persistent+"/"+t.sectors:"待核"}</p>`;
  }
  const last=trend.at(-1);
  const summary=`<details class="check"><summary>逐日市场回看 · ${trend.length} 日</summary>
    <small>末日名册回看，存在幸存者偏差。指数各比前一留档收盘。仅按当日及此前量价描述，不回填原判。</small>
    ${trend.map((t,i)=>`<details><summary>${esc(t.day)} · 中位 ${p(t.middle)}</summary>${line(t,i)}</details>`).reverse().join("")}</details>`;
  if(page==="learning")return summary;
  const plan=[
    ["规则 · 二次启动","核对前高和启动量能能否延续，跌回突破区或量价失配时停止确认"],
    ["战法 · 多头趋势缩量回踩","核对支撑和企稳，放量破位时停止确认"],
    ["战法 · 平台放量突破","核对平台上沿和量能，冲高回落跌回平台时停止确认"],
    ["相对强势收涨","核对相对强度及板块联动，缺有效限价不判未封板"],
    ["前高收跌","风险回看，核对高位回撤及承接，不能据此判定断板"],
    ["相邻收跌","弱势观察，核对下跌范围和行业扩散，不能据此认定信号失效"]
  ];
  const phases=["连续两段收涨","转为收涨","前强后平跌","两段未收涨"];
  const tags=plan.map(([name,note],i)=>{
    const known=i<3?m.scan?.stats?.[name]?.known:m.rows.some(r=>r.recap);
    if(!known)return `<p>${esc(name)} · 缺证</p>`;
    const rows=m.rows.filter(r=>(i<3?r.observed:r.recap)?.includes(name));
    const flags=rows.filter(r=>r.st).length;
    return `<p><button data-recap="${esc(name)}" ${rows.length?"":"disabled"}>${esc(name)} · ${rows.length} 只 →</button>
      ${flags?"其中风险标记 "+flags+" 只，仅回看。":""}${note}</p>`;
  }).join("");
  return `<section class="check" data-card-id="close-review"><h3>收盘复盘 · ${esc(m.day)} · 历史复算</h3>
    ${line(last,trend.length-1)}
    <p>市场风险 · ${esc(data.phase||"方向未确认")}，${esc(data.level==="活跃"?"活跃样本，先核风险":discipline(data.level,data.phase,false))}。仅为样本观察。</p>
    <p>可能解释 · ${last.middle>0&&last.volume<0?"价格修复未伴随成交股数增加，持续性仍需确认。":"量价同向性须结合资金方向和公告再核。"}缺同日可靠新闻与资金证据，未归因。</p>
    ${summary}
    <details class="check"><summary>板块轮动 · 前后两个 5 日区间</summary>
    <p>相对变化为近 5 日减上证，单位为百分点。连续收涨天数不代表资金持续流入。主线、龙头、中军、补涨及掉队须原角色证据。</p>
    ${phases.map(label=>{const a=m.sectors.filter(s=>s.rotation===label);return `<details><summary>${label} · ${a.length} 个</summary>${a.map(s=>`<p><button data-linked="${esc(s.name)}">${esc(s.name)} →</button> 连涨 ${s.up_days} 日 · 5 日 ${p(s.returns["5"])} · 相对上证 ${s.relative5==null?"待核":Number(s.relative5).toFixed(2)}</p>`).join("")}</details>`}).join("")}</details>
    <h3>下一交易日观察预案 · 历史研究</h3>
    <p>盘前核公告与交易资格，竞价核真实撮合，盘中核独立报价、量能及风险。缺证暂停确认，硬风险优先。以下只列历史条件，不生成正式计划或通知。</p>
    <p>行业复核 · ${m.sectors.filter(s=>s.rotation===phases[0]).map(s=>`<button class="text-link" data-linked="${esc(s.name)}">${esc(s.name)}</button>`).join("　")||"暂无可列行业"}。复核相对强度和净流，转弱或冲突即暂停。</p>
    ${tags}
    <details class="check"><summary>接力预案 · 分档核验条件</summary>
    <p>一进二 · 上方可查原报首板，仍待母榜与连续交易资格。二进三 · 上方可查原报二板，仍待母榜与同口径连续记录。不能按相邻涨幅推断。</p>
    <p>龙头接力 · 待点时题材、主线角色与封单轨迹。盘前复核更正，09:25 核撮合价量额，09:30 后核承接。风险拦截、原依据撤回或交易资格变化时停止确认。</p>
    <p>正式遗漏、撤回与误判另查冻结批次。缺少原判不以收盘补写。</p></details>
    </section>`;
}

function renderReceipts(box,page,m,studies,batch,prefs,sample){
  const researchWatch=new Set(prefs?.codes||[]);
  const s=m.stats, usable=r=>r.state==="有成交记录";
  const universe=m.rows, valid=universe.filter(usable);
  const history=new Map(studies.filter(r=>r.last.trade_date===m.day).map(r=>[r.entity.slice(-6)+"."+r.entity.slice(0,2),r]));
  const pct=r=>100*(Number(r.close)/Number(r.opening)-1);
  const industries=new Map();
  for(const r of valid){
    if(!r.industry)continue;
    if(!industries.has(r.industry))industries.set(r.industry,[]);
    industries.get(r.industry).push(r);
  }
  const index=m.indexes.map(i=>`<article><strong>${esc(i.name)}</strong> · ${esc(i.code)}
    <h2>${esc(i.close)} 点</h2><b>${i.pct==null?"缺前次收盘":esc(i.change)+" 点（"+esc(i.pct)+"%）"}</b>
    ${indexTrace(i.series)}<p>量 ${receiptMoney(i.volume_shares)} 股 · 额 ${receiptMoney(i.amount_cny==null?null:Number(i.amount_cny)/1e8)} 亿元</p>
    <small>前次 ${esc(i.prior_day||"待核")} · 源时 ${i.source_time?esc(stamp(i.source_time)):"缺证"} · 实收 ${esc(stamp(i.received))}（北京）</small></article>`).join("");
  const comparable=m.indexes.filter(i=>i.prior_day&&i.pct!=null&&i.series?.at(-2)?.[1]!=null);
  const indexDays=[...new Set(comparable.map(i=>i.prior_day))];
  const direction=i=>Number(i.close)-Number(i.series.at(-2)[1]);
  const marketFacts=indexDays.length===1?`<p>指数同向性 · 对比 ${esc(indexDays[0])} 收盘，${comparable.length} 个可比指数中
    上涨 ${comparable.filter(i=>direction(i)>0).length} · 持平 ${comparable.filter(i=>direction(i)===0).length} · 下跌 ${comparable.filter(i=>direction(i)<0).length}。指数成分重叠，不折算市场情绪分。</p>`:"";
  const changes=valid.flatMap(r=>{
    const h=history.get(r.code);
    const prior=h?h.points.at(-1)?.previous:r.window?.previous;
    const last=h?h.points.at(-1)?.close:r.close;
    return prior>0&&last>0?[Number(last)-Number(prior)]:[];
  });
  const summary=`<div class="section-head"><h2>市场数据 · ${esc(m.day)}</h2><b>历史观察 · 非实时</b></div>
    ${index?`<p>同花顺扶摇 · 指数日线，涨跌对比前次收盘</p><div class="index-grid">${index}</div>`:
      `<p class="warning">上证指数、深证成指、创业板指等 · ${s.index_error?"指数原件核对失败":"未取得同日指数日线"}，不以个股替代。</p>`}
    ${m.local_history?`<p>通达信本机 · ${esc(m.local_history.start)} 起 103 日完整窗口 ${m.local_history.count} 只 · 较短连续末段 ${m.local_history.partial||0} 只 · 已有扶摇 ${history.size} 只。展开候选查看日 K、策略及逐日复盘。历史成交额按浮点近似值观察。</p>`:""}
    ${m.status_evidence?`<p>BaoStock 同日名册 · ${Object.entries(m.status_evidence.counts).map(([k,v])=>esc(k)+" "+v).join(" · ")} · 实收 ${esc(stamp(m.status_evidence.received))}（北京）</p>`:""}
    ${m.prior_evidence?`<p>通达信 · ${Object.entries(m.prior_evidence.counts).map(([k,v])=>esc(k)+" "+v).join(" · ")}。快照缺日期，已核同源四价、量额，未用作适用前收。</p>`:""}
    ${m.field_evidence?`<p>通达信同日扩展 · ${Object.entries(m.field_evidence.counts).map(([k,v])=>esc(k)+" "+v).join(" · ")} · 显示值仅供历史核对，资金零值不代表无流入。</p>`:""}
    ${marketFacts}
    ${changes.length?`<p>情绪观察 · ${changes.length} 只相邻未复权收盘比较，涨 ${changes.filter(n=>n>0).length} · 平 ${changes.filter(n=>n===0).length} · 跌 ${changes.filter(n=>n<0).length}。权益变动未核，不能代表全市场。</p>`:""}
    ${m.sectors?.length?`<p>行业指数 ${m.sectors.length} 个 · ${[1,5,20,60].map(n=>n+" 日收高 "+m.sectors.filter(i=>i.returns[n]>0).length+" 个").join(" · ")}</p>`:s.sector_error?"<p>行业指数窗口待核</p>":""}
    <div class="receipt-summary">
      <span>通达信候选 <b>${universe.length} 只</b>${s.pages} 批日线 · ${s.profiles} 只资料</span>
      <span>可汇总 <b>${s.accepted} 只</b>${industries.size} 个行业样本</span>
      <span>原报成交量合计 <b>${receiptMoney(s.shares==null?null:s.shares/1e8)} 亿股</b>仅可汇总记录</span>
      <span>原报成交额合计 <b>${receiptMoney(s.wan==null?null:Number(s.wan)/10000)} 亿元</b>按原报万元换算</span>
    </div>
    <p>收盘较开盘 · 高于 ${s.up}　相同 ${s.flat}　低于 ${s.accepted-s.up-s.flat}　<span class="muted">仅比较日内开收，不是较昨收涨跌家数。</span></p>
    <p class="warning">候选名册未核全市场分母。通达信仅有日期，源时和实收时间缺失，原报不含盘后分项。缺适用前收、完整交易状态、独立核价，正式市场宽度、赚钱效应、情绪与大盘风险待核。</p>
    <details class="check"><summary>原件核对 · ${Object.entries(s.counts).map(([k,n])=>esc(k)+" "+n).join(" · ")}</summary>
      <p>行情整批未通过 ${s.failed} · 资料整批未通过 ${s.failed_info}。零量额不推断停牌。量额区间冲突指原报金额与股数及高低价无法相容。</p>
      <p>名册摘要 ${esc(m.roster)} · 读取于 ${esc(stamp(m.created))}（北京）</p>
      ${m.pages.map((v,i)=>`<p>日线页 ${i+1} · ${esc(v)}</p>`).join("")}</details>`;
  const lists=["lookup","market","tracking","home","review","pools","studyHits"].includes(page);
  const sector=page==="market"||page==="review";
  const sectors=[...(m.sectors||[])].sort((a,b)=>b.returns["5"]-a.returns["5"]);
  const limitCounts=new Map();
  for(const r of universe){
    const item=r.limit_observation;
    if(!item?.upper||!r.industry)continue;
    const n=limitCounts.get(r.industry)||{valid:0,up:0,down:0,touch:0};
    n.valid++;
    n.up+=Number(item.tags.includes("收盘达上限"));
    n.down+=Number(item.tags.includes("收盘达下限"));
    n.touch+=Number(item.tags.includes("触板未封"));
    limitCounts.set(r.industry,n);
  }
  const industryEvidence=i=>{
    const n=limitCounts.get(i.name);
    const x=i.sample;
    if(!x)return "<p>行业成分与基准未对齐。</p>";
    return `<p>行业样本 · ${esc(x.phase||"方向待核")} · 同期 ${x.aligned}/${x.count} 只 · 相邻收盘中位 ${moodPct(x.middle)} · 上涨家数 ${x.previous_up??"待核"} → ${x.up??"待核"}</p>
      <p>${[1,5,20].map(n=>n+" 日收涨 "+(x.rising[n]??"待核")+" 天 · 相对上证 "+(x.relative[n]==null?"待核":Number(x.relative[n]).toFixed(2)+" 个百分点")).join("<br>")}</p>
      <p>有成交记录 ${x.count} 只 · ${x.shares==null?"成交量待核":receiptMoney(x.shares)+" 股"} · ${x.wan==null?"成交额待核":receiptMoney(Number(x.wan)/10000)+" 亿元"}。净流向待核。 ${n?`通达信同日限价覆盖 ${n.valid} 只 · 收盘达上限 ${n.up} 只 · 达下限 ${n.down} 只 · 触板未封 ${n.touch} 只`:"未覆盖当日限价"}。</p>`;
  };
  const sectorPanel=sector&&sectors.length?`<h3>通达信行业指数 · ${sectors.length} 个</h3>
    <p>按近 5 日收盘变化排序。走势以首日为 100，按指数自身收盘计算，非资金流。行业归属时点待核。</p>
    <details class="check"><summary>展开近 1、5、20、60 日变化与走势</summary>
    <p>阶段仅描述历史行业样本。行业日涨且个股中位同涨时，近五日未涨记修复，前五日未涨而近五日转涨记启动，两段收涨且上涨家数增加记扩散，否则持续。日跌、中位跌且前强后弱记退潮，日涨跌与中位相反或近五日涨而当日跌记分歧。其余待核。缺点时成分，不能确认正式主线。</p>
    ${sectors.map(i=>`<details class="check" data-sector-index><summary>${esc(i.name)} · ${esc(i.code)} · ${esc(i.sample?.phase||"方向待核")}　${[1,5,20,60].map(n=>n+" 日 "+esc(i.returns[n])+"%").join("　")}</summary>
      ${industryEvidence(i)}${indexTrace(i.series)}<p>通达信本机日线 · 截至 ${esc(m.day)} · 实收时刻缺失</p><button data-linked="${esc(i.name)}">查看关联股票</button></details>`).join("")}</details>`:"";
  const sectorIndex=new Map(sectors.map(i=>[i.name,i]));
  function sectorLink(r){
    const i=sectorIndex.get(r.industry);
    if(!i)return "行业指数缺证";
    return esc(i.name)+"指数 · "+[1,5,20,60].map(n=>n+" 日 "+esc(i.returns[n])+"%").join(" · ");
  }
  const groups=[...industries].map(([name,rs])=>({name,n:rs.length,
    move:rs.reduce((v,r)=>v+pct(r),0)/rs.length,wan:rs.reduce((v,r)=>v+Number(r.wan),0)}))
    .sort((a,b)=>b.move-a.move);
  const byIndustry=new Map(groups.map(g=>[g.name,g]));
  function peerMove(r){
    const g=byIndustry.get(r.industry);
    if(!usable(r)||!g||g.n<2)return "缺可比同行样本";
    const others=(g.n*g.move-pct(r))/(g.n-1);
    return "同行其余 "+(g.n-1)+" 只等权开收变化 "+others.toFixed(2)+"%，本股相差 "+(pct(r)-others).toFixed(2)+" 个百分点";
  }
  const scan=m.scan;
  const strategyTag=k=>/^(规则|战法|形态) · /.test(k);
  const picked=r=>r.observed?.some(strategyTag);
  const picks=scan?universe.filter(picked):[];
  const pools=Object.entries(sample?.pool_requirements||{});
  const known=Object.entries(scan?.stats||{}).filter(([,t])=>t.known);
  const predicate=name=>known.filter(([k])=>k.startsWith(name+" · "));
  const chooser=["home","pools","studyHits"].includes(page);
  const menu=chooser?`<div class="brief">
    <div><b>系统精选池</b><br>${run?'<button data-route-pool>查看正式批次 →</button>':"缺正式批次、独立核价与风险结论，暂不判定"}</div>
    <div><b>综合策略选中池 · 历史研究</b><br><button data-browse="hits" ${scan?"":"disabled"}>${scan?"规则、战法或形态满足 "+picks.length+" 只 · 去重":"缺可核对的统计"}</button></div></div>
    <details class="check" ${page==="home"?"open":""}><summary>22 个专项池 · 仅查研究分项</summary>
    ${pools.length?poolSections(pools.map(([name])=>name),(name,i)=>name==="重点跟踪"?
      '<button data-tracking>重点跟踪 → 关注</button>':
      `<button data-browse="${i}">${esc(name)}<small>${predicate(name).length||"缺证"}${predicate(name).length?" 项可查":""}</small></button>`):"池目录暂不可读"}</details>
    <p id="pool-help" role="status">点击池名查看依据。满足任一分项不代表正式入池。</p>`:"";
  const strong=sectors.filter(i=>i.returns["5"]>0).slice(0,3);
  const times=m.indexes.map(i=>Date.parse(i.received)).filter(Number.isFinite);
  const leaders=!["market","review"].includes(page)?[]:valid.flatMap(r=>{
    const h=history.get(r.code),prev=h?h.points.at(-1)?.previous:r.window?.previous;
    return prev>0&&r.close>prev?[{r,change:(r.close/prev-1)*100}]:[];
  }).sort((a,b)=>b.change-a.change).slice(0,3);
  const glance=`<div class="brief">
    ${historyMood(m)}
    <div><b>资金动向与重要催化</b><br>净流量缺证 · <button class="text-link" data-news>新闻公告待核 →</button></div>
    <div><b>强势行业 · 近 5 日</b><br>${strong.map(i=>`<button class="text-link" data-peer="${esc(i.name)}">${esc(i.name)} · ${esc(i.sample?.phase||"方向待核")} +${Number(i.returns["5"]).toFixed(2)}% →</button>`).join(" ")||(sectors.length?"未见收高":"指数缺证")}</div>
    <div><b>新发现股票 · 历史</b><br>${picks.slice(0,3).map(r=>`<button class="text-link" data-stock="${esc(r.code)}">${esc(r.name)} →</button>`).join(" ")||(scan?"可判分项未见命中":"缺扫描结果")}<br>按名册展示 · 实时见盘中发现</div>
    <div><b>风险预警</b><br>名册风险标记 ${universe.filter(r=>r.st).length} 只 · 时点未核<br>独立核价、公告与失效位待核</div></div>
    <small>相邻未复权收盘，仅限样本。非全市场情绪、实际收益或实时推荐。</small>`;
  const dashboard=page==="overview"?`<div class="section-head"><b>历史观察 · ${esc(m.day)}</b><button data-goto="session">盘中发现 →</button></div>
    <small>扶摇指数最近实收 · ${times.length?esc(stamp(new Date(Math.max(...times)).toISOString()))+" 北京时间":"待核"}　通达信实收待核</small>
    <div id="desk-live"></div><div id="receipt-clock">正在核对刷新状态…</div>
    <div class="tape-six">${m.indexes.map(i=>`<div>${esc(i.name)}<strong>${esc(i.close)}</strong><span class="${i.pct>0?"rising":i.pct<0?"falling":""}">${i.pct==null?"前收缺证":(i.pct>0?"+":"")+esc(i.pct)+"%"}</span></div>`).join("")||"指数缺证"}</div>
    ${glance}
    ${m.mood?.trend?.length>=2?`<p>历史风险变化 · 连续 42 日 ${m.mood.trend.at(-1).count} 只 · 下十分位 ${moodPct(m.mood.trend.at(-2).tail)} → ${moodPct(m.mood.trend.at(-1).tail)} · 另查前高收跌 ${m.recap_error||!universe.some(r=>r.recap)?"待核":universe.filter(r=>r.recap?.includes("前高收跌")).length+" 只"}。下个交易日先复核回撤和行业持续性，冲突即暂停。</p>`:""}
    <button data-goto="review">收盘复盘与下一交易日观察 →</button><details class="check"><summary>指数走势、来源与覆盖核对</summary>${summary}</details>`:"";
  const recap=["market","review"].includes(page)?`${glance}${archiveClose(m,page)}
    <p>样本收涨前列 · ${leaders.map(({r,change})=>`<button class="text-link" data-stock="${esc(r.code)}">${esc(r.name)} +${change.toFixed(2)}%</button>`).join(" ")||"无可展示样本"}。未复权，非龙头认定。</p>
    <p>概念、龙头／中军／补涨关系缺点时依据。行业可核多期变化，不能据此推断资金流向。</p>
    ${page==="review"?"<p>漏选归因、信号失效与次日预案缺正式原判及后续事件，当前仅回看历史样本。</p>":""}`:"";
  const families=studies[0]?.study?.families||[];
  const components=families.map((f,i)=>({
    label:f.name+" · "+(f.observed.map(v=>v.split(" ")[0]).join("、")||"缺原始分项"),
    codes:new Set([...history].filter(([,h])=>h.study.families[i]?.observed.length).map(([code])=>code))
  }));
  const factorMenu=chooser?`<select aria-label="因子证据筛选" id="factor-choice">
    <option value="">不限因子证据</option>
    <optgroup label="全样本 · 原始字段">
      <option value="turnover">有换手率</option><option value="amount">有原报成交额</option>
      <option value="cap">有流通市值</option>
    </optgroup>
    <optgroup label="扶摇 ${history.size} 只 · 已计算策略分项">
      ${components.map((f,i)=>`<option value="${i}" ${f.codes.size?"":"disabled"}>${esc(f.label)} · ${f.codes.size?f.codes.size+" 只有依据":"未判定"}</option>`).join("")}
    </optgroup>
    <optgroup label="扩展因子 · 缺同日原始评分">
      ${(sample?.missing_extensions||[]).map(n=>`<option disabled>${esc(n)} · 缺证</option>`).join("")}
    </optgroup></select>`:"";
  const oldChecks=m.legacy_conditions||{};
  const oldOptions=Object.entries(oldChecks).map(([id,t])=>
    `<option value="legacy/${esc(id)}">短线分项 · ${esc(t.name)} · 满足 ${t.hits} / 可判 ${t.known}</option>`).join("");
  const conditionOptions=scan?Object.entries(scan.stats).filter(([,t])=>t.known).map(([k,t])=>
    `<option value="${esc(k)}">${esc(k)} · 满足 ${t.hits||0} / 可判 ${t.known}</option>`).join(""):"";
  box.innerHTML=(m.legacy_error?'<p class="warning">短线分项索引未通过核对，其他筛选仍可使用。</p>':"")+(m.scan_error?'<p class="warning">扩围统计核对失败，仍可逐股查看日线。</p>':"")+
    (dashboard|| (page==="market"?summary:
    `<h2>${page==="tracking"?"我的研究自选 · 与盘中重点跟踪分列":page==="lookup"?"候选名册搜索":page==="review"?"行业与个股日内回看":page==="pools"?"选股池分项筛选":"日线候选核对"} · ${esc(m.day)}</h2>
    <p>通达信 · ${universe.length} 只候选 · 仅日线原件，发布与实收时间待核。历史研究，不作正式推荐。</p>`))+menu+recap+
    coverage(scan)+
    (lists?`${sectorPanel}${sector?`<h3>行业样本 · 等权日内开收变化</h3>
      <p>按组内个股从开盘到收盘的变化均值排列。行业归属时间未核，不能判定跨日强弱、持续性、资金方向或龙头。</p>
      <details class="check"><summary>查看全部 ${groups.length} 组及关联股票</summary>
      <div class="industry-list">${groups.map((g,i)=>`<button data-ind="${i}">${esc(g.name)} · ${g.n} 只 · 开收 ${g.move.toFixed(2)}% · ${receiptMoney(g.wan/10000)} 亿元</button>`).join("")}</div></details>`:""}
      <p>十四条件 · 原股价分项（收盘低于 40 元）满足 ${s.price_matches} / ${s.accepted}，单项满足不代表入池。</p>
      ${page==="tracking"?`<p>输入名称或代码查全部 ${universe.length} 只证券，无需策略命中。清空搜索回到自选。</p>
        <button id="watch-reset">只看我的自选</button>`:""}
      <div class="receipt-tools">
      ${page==="lookup"?"":'<input type="search" id="receipt-find" placeholder="名称、代码或行业" aria-label="筛选候选名册">'}
      <select aria-label="筛选范围" id="receipt-scope">
      <option value="all">全部候选</option><option value="price">股价分项满足</option><option value="study">有多日研究</option><option value="watch">研究自选</option>
      <option value="risk">资料标记风险</option><option value="except">异常及缺失</option></select>
      ${scan||oldOptions||["market","review"].includes(page)?`<select id="receipt-condition" aria-label="历史分项筛选"><option value="">不限研究分项</option>${oldOptions}${conditionOptions}${["review","market"].includes(page)?["相对强势收涨","前高收跌","相邻收跌"].map(t=>`<option>${t}</option>`).join(""):""}</select>`:""}
      ${factorMenu}<select id="receipt-sort" aria-label="候选排序"><option value="code">代码顺序</option><option value="amount">原报成交额从高到低</option><option value="move">日内开收变化从高到低</option></select></div>
      <small>开收变化不等于日涨跌幅。量为股，额为万元，均不含盘后分项。</small>
      <p id="watch-status" role="status">${!prefs?"自选读取失败，请刷新重试。":prefs.editable?"自选保存在本机。仅当日授权名册内且采集已运行时参与重点调度，实际回执看盘中发现。不会自动交易或发送通知。":"研究自选仅可在本机电脑修改。"}</p>
      <p id="legacy-note" class="muted" hidden></p><p id="receipt-total" role="status"></p>
      <button id="receipt-copy" type="button" disabled>复制历史筛选代码</button>
      <small role="status" id="receipt-copy-state"></small><div id="receipt-list"></div><div class="receipt-tools">
      <button id="receipt-prev">上一页</button><button id="receipt-next">下一页</button></div>`:
      '<div class="receipt-tools"><button data-goto="market">行业与候选行情 →</button><button data-goto="lookup">搜索全部候选 →</button><button data-goto="learning">研究命中回看 →</button></div>');
  box.querySelector("[data-tracking]")?.addEventListener("click",()=>navigate("tracking"));
  box.querySelector("[data-route-pool]")?.addEventListener("click",()=>navigate("pools"));
  box.querySelector("[data-news]")?.addEventListener("click",()=>navigate("events"));
  if(dashboard)deskClock($("receipt-clock"));
  box.querySelectorAll("[data-peer],[data-stock]").forEach(b=>b.onclick=()=>{
    const target=b.dataset.peer?"market":"lookup";
    const jump={page:target,industry:b.dataset.peer||null,query:b.dataset.peer||b.dataset.stock};
    if(target===page)applyJump(jump);
    else{deskJump=jump;navigate(target)}
  });
  if(!lists){
    box.querySelectorAll("[data-goto]").forEach(b=>b.onclick=()=>navigate(b.dataset.goto));
    return;
  }
  function candle(r){
    if(!usable(r))return "";
    const top=Number(r.high),span=top-Number(r.low);
    const y=x=>span?8+72*(top-Number(x))/span:44;
    const a=y(r.opening),b=y(r.close),color=a>b?"#b13c39":b>a?"#007e75":"#456582";
    return `<svg class="single-day" role="img" aria-label="单日开高低收" viewBox="0 0 324 88">
      <path stroke="${color}" d="M40 ${y(r.high)}V${y(r.low)}"/>
      <rect fill="${color}" x="30" y="${Math.min(a,b)}" width="20" height="${Math.max(1,Math.abs(a-b))}"/>
      <text x="74" y="21">高 ${receiptPrice(r.high)}　低 ${receiptPrice(r.low)}</text>
      <text x="74" y="47">开 ${receiptPrice(r.opening)}　收 ${receiptPrice(r.close)}</text>
      <text x="74" y="73">${esc(m.day)} · 单根日 K</text></svg>`;
  }
  const field=$(page==="lookup"?"query":"receipt-find"),scope=$("receipt-scope"),sort=$("receipt-sort");
  if(page==="tracking"&&prefs)scope.value="watch";
  const factor=$("factor-choice");
  const condition=$("receipt-condition");
  function factorMatch(r){
    switch(factor?.value){
      case undefined:case "":return true;
      case "turnover":return r.extra?.turnover_pct!=null;
      case "amount":return usable(r)&&r.wan!=null;
      case "cap":return r.extra?.float_cap_cny!=null;
      default:return components[Number(factor.value)]?.codes.has(r.code);
    }
  }
  if(factor)factor.onchange=()=>resetList();
  if(page==="pools")scope.value=scan?"study":"price";
  if(scan&&["home","review"].includes(page))scope.value="study";
  if(page==="review")sort.value="move";
  let start=0,industry=null;
  const size=30, list=$("receipt-list");
  const normalize=v=>v.normalize("NFKC").toUpperCase().replace(/\s/g,"");
  let selectedPool=scan&&["pools","studyHits"].includes(page)?"hits":"";
  const poolFilter=r=>selectedPool==="hits"?picked(r):!selectedPool||
    r.observed?.some(k=>k.startsWith(pools[Number(selectedPool)][0]+" · "));
  function explain(){
    if(!chooser)return true;
    box.querySelectorAll("[data-browse]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.browse===selectedPool)));
    if(!selectedPool||selectedPool==="hits"){
      $("pool-help").textContent=selectedPool?"规则、战法或形态任一命中 · 再次点击取消，仅供研究":"点击池名查看依据。分项满足不代表正式入池。";
      return true;
    }
    const [name,need]=pools[Number(selectedPool)],items=predicate(name);
    $("pool-help").textContent=name+" · "+need+"。"+(items.length?"任一分项满足，点击同一池取消":"缺可判证据，无法列出入池结果");
    return !!items.length;
  }
  function show(){
    const ready=explain();
    const q=normalize(field.value);
    const rows=universe.filter(r=>{
      if(!ready||!poolFilter(r)||!factorMatch(r))return false;
      if(condition?.value?.startsWith("legacy/")){
        if(!r.legacy_checks?.includes(condition.value.slice(7)))return false;
      }else if(condition?.value&&!r.observed?.includes(condition.value)&&!r.recap?.includes(condition.value))return false;
      if(scope.value==="price"&&r.price_check!==true)return false;
      if(industry&&(!usable(r)||r.industry!==industry))return false;
      if(scope.value==="watch"&&!researchWatch.has(r.code)||scope.value==="study"&&!history.has(r.code)&&!r.window||
        scope.value==="risk"&&!r.st||scope.value==="except"&&usable(r))return false;
      return !q||[r.name,r.code,r.code.slice(-2)+r.code.slice(0,6),r.industry||""].some(v=>normalize(v).includes(q));
    });
    if(sort.value!=="code"){
      const metric=sort.value==="amount"?r=>Number(r.wan):pct;
      rows.sort((a,b)=>usable(a)&&usable(b)?metric(b)-metric(a):Number(usable(b))-Number(usable(a)));
    }else rows.sort((a,b)=>a.code.localeCompare(b.code));
    if(start>=rows.length)start=0;
    const legacyChoice=condition?.value?.startsWith("legacy/")?oldChecks[condition.value.slice(7)]:null;
    $("legacy-note").hidden=!legacyChoice;
    $("legacy-note").textContent=legacyChoice?"短线历史分项 · "+legacyChoice.name+"。仅此条件满足，不等于整套战法或正式入选。打开日 K 详情核对原日线分项。":"";
    $("receipt-total").textContent=!ready?"证据不足，未判定":rows.length?`匹配 ${rows.length} 只 · 第 ${start+1}–${Math.min(rows.length,start+size)} 只`:
      scope.value==="watch"?"暂无匹配自选，可从全部候选展开个股添加。":"没有匹配候选";
    const copy=$("receipt-copy"), note=$("receipt-copy-state");
    const codes=[...new Set(rows.map(r=>r.code).filter(v=>/^\d{6}\.(SH|SZ|BJ)$/.test(v)))];
    copy.disabled=!ready||!codes.length||codes.length!==rows.length;
    note.textContent=copy.disabled?"无可复制清单":"全部匹配 "+codes.length+" 只 · 含市场后缀，仅研究";
    copy.onclick=async function write(){
      const valid=()=>copy.isConnected&&copy.onclick===write&&!exiting&&!document.hidden&&accessState?.state==="paired";
      if(!valid()||copy.disabled)return;
      copy.disabled=true;
      try{
        const res=await apiFetch("/api/access",{cache:"no-store"});
        const info=res.ok&&await res.json();
        if(!valid()||info?.state!=="paired"||info.expires_at!==accessState.expires_at||!(Date.parse(info.expires_at)>Date.now()))throw Error();
        await navigator.clipboard.writeText(codes.join("\n"));
        if(valid())note.textContent=m.day+" 已复制 "+codes.length+" 个历史研究代码";
      }catch{
        if(valid())note.textContent="复制未完成，请核对登录及剪贴板权限。";
      }finally{if(valid())copy.disabled=false;}
    };
    $("receipt-prev").disabled=!start;
    $("receipt-next").disabled=start+size>=rows.length;
    list.innerHTML=rows.slice(start,start+size).map((r,j)=>{
      const h=history.get(r.code);
      const move=usable(r)?"开收 "+pct(r).toFixed(2)+"%":esc(r.state);
      const adjacent=h?Number(h.points.at(-1).pct_display):r.window?100*(Number(r.close)/Number(r.window.previous)-1):NaN;
      const daily=Number.isFinite(adjacent)&&(!h||h.points.at(-1).pct_display!=null)?" · 较前次收盘 "+adjacent.toFixed(2)+"%":"";
      const flags=r.st?" · 通达信风险标记，时点待核":"";
      return `<details class="check"><summary><strong>${esc(r.name)} · ${esc(r.code)}</strong>　收 ${receiptPrice(r.close)}${selectedPool?" · "+esc(r.observed.filter(k=>selectedPool==="hits"?strategyTag(k):k.startsWith(pools[Number(selectedPool)][0]+" · " )).join("、")):""}<br>${esc(r.industry||"行业待核")}　${move}${esc(daily)}${flags}</summary>
        ${r.recap?.length?`<p>复盘 · ${esc(r.recap.join("、"))}</p>`:""}${r.observed?`<p>末日满足 · ${esc(r.observed.join("、")||"无已知满足项")}。仅研究分项。</p>`:""}
        ${r.limit_observation?.upper?`<p>通达信原报 · 上限 ${esc(r.limit_observation.upper)} 元 · 下限 ${esc(r.limit_observation.lower)} 元 · ${esc(r.limit_observation.tags.join("、")||"未达收盘限价")} · ${esc(r.limit_observation.issue||"仅限当日价格观察")}</p>`:r.limit_observation?"<p>"+esc(r.limit_observation.issue)+"</p>":""}
        ${candle(r)}${usable(r)?`<p>最高价至收盘回落 ${esc(r.drawdown_pct)}% · 股价分项${r.price_check?"满足":"未达"} · 原报折合 ${receiptMoney(r.amount_display_cny)} 元，精度以万元显示值为限。</p>`:""}<p>开 ${receiptPrice(r.opening)}　高 ${receiptPrice(r.high)}　低 ${receiptPrice(r.low)}　收 ${receiptPrice(r.close)} 元 · ${receiptMoney(r.shares)} 股 · ${receiptMoney(r.wan)} 万元</p>
        <p>${sectorLink(r)}</p><p>行业联动 · ${peerMove(r)}。行业归属时点待核，仅对比同日开收。</p><p>原页 ${r.page??"待核"} · 原报复权因子 ${esc(r.forward_factor??"待核")}（单日值不证明跨日关系） · ${esc(r.state)} · ${h?"扶摇相邻收盘变化 "+researchChange(h.points.at(-1)):r.window?"通达信 "+r.window.count+" 日 · 前次收盘 "+esc(r.window.previous)+" 元 · MA20 "+(r.window.ma20==null?"缺证":esc(r.window.ma20)+" 元")+" · 20 日高点回撤 "+(r.window.drawdown==null?"缺证":esc(r.window.drawdown)+"%"):"缺适用前收和多日走势，无法判定趋势或涨跌幅"}。同日名册状态 ${esc(r.roster_status||"待核")} · 独立核价、新闻及公告风险待核。</p>
        ${r.prior_hint?`<p>通达信快照前收 ${esc(r.prior_hint.value)} 元 · 快照缺日期，仅供对照。${r.window&&Number(r.window.previous)!==Number(r.prior_hint.value)?"与前次收盘不同，待核。":""}</p>`:""}
        ${r.extra?.amount_to_float_pct!=null?`<p>成交额占流通市值 ${esc(r.extra.amount_to_float_pct)}% · 通达信同日显示口径，非换手率。同一收盘原始时点待核，仅作 LX-03 历史观察。</p>`:""}
        ${r.extra?`<p>通达信扩展页 ${r.extra.page} · 流通市值 ${receiptMoney(r.extra.float_cap_cny/1e8)} 亿元 · 总市值 ${receiptMoney(r.extra.total_cap_cny/1e8)} 亿元 · 换手 ${esc(r.extra.turnover_pct)}%</p>`:""}
        ${h?`<p>同日量价对照 · ${esc(h.comparison)}。金额显示精度及成交范围未统一，不构成独立核价。</p>`:""}
        <div class="receipt-tools"><button data-watch="${j}" ${prefs?.editable?"":"disabled"}>${researchWatch.has(r.code)?"移出研究自选":"加入研究自选"}</button>
        ${h||r.window?`<button data-open="${j}">日 K、策略与复盘 →</button>`:""}</div></details>`;
    }).join("");
    list.querySelectorAll("[data-watch]").forEach(b=>b.onclick=()=>{
      const code=rows[start+Number(b.dataset.watch)].code;
      const selected=!researchWatch.has(code), status=$("watch-status");
      b.disabled=true;
      status.textContent="正在保存自选…";
      savingWatch=savingWatch.then(async()=>{
        const res=await sendAccess("research-watch",{code,selected});
        if(res.status===401)return leaveWorkspace();
        if(!res.ok)throw Error();
        const saved=await res.json();
        researchWatch.clear();
        saved.codes.forEach(c=>researchWatch.add(c));
        if(!box.isConnected)return;
        status.textContent=code+(selected?" 已加入研究自选":" 已移出研究自选");
        if(scope.value==="watch"||!b.isConnected)show();
        else b.textContent=selected?"移出研究自选":"加入研究自选";
      }).catch(()=>{status.textContent="保存未确认，请刷新后核对自选。"}).finally(()=>{b.disabled=false});
    });
    list.querySelectorAll("[data-open]").forEach(b=>b.onclick=()=>{
      const code=rows[start+Number(b.dataset.open)].code;
      const r=history.get(code);
      studyPosition=r?{batch,query:"",window:0,entity:r.entity,from:page}:{localCode:code,from:page};
      studyPosition.selection={page,code,start,industry,query:field.value,scope:scope.value,
        sort:sort.value,factor:factor?.value,selectedPool,condition:condition?.value};
      navigate("research");
    });
  }
  const resetList=()=>{start=0;show()};
  function applyJump(jump){
    field.value=jump.query;industry=jump.industry;scope.value="all";
    if(condition)condition.value="";
    if(factor)factor.value="";
    selectedPool="";
    if(page==="lookup")field.dispatchEvent(new Event("input"));else resetList();
    if(!industry)list.querySelector("details")?.setAttribute("open","");
    $("receipt-total").scrollIntoView({block:"center"});
  }
  box.querySelectorAll("[data-browse]").forEach(b=>b.onclick=()=>{
    selectedPool=b.dataset.browse===selectedPool?"":b.dataset.browse;
    if(condition)condition.value="";
    if(factor)factor.value="";
    field.value="";industry=null;scope.value="all";resetList();
    $("pool-help").scrollIntoView({block:"center"});
  });
  function search(){
    industry=null;
    if(page==="tracking"){
      scope.value=field.value.trim()?"all":"watch";
      selectedPool="";
      if(condition)condition.value="";
      if(factor)factor.value="";
    }
    resetList();
  }
  field.addEventListener("input",search);
  if(page==="tracking")$("watch-reset").onclick=()=>{field.value="";search()};
  scope.onchange=sort.onchange=resetList;
  if(condition)condition.onchange=resetList;
  box.querySelectorAll("[data-recap]").forEach(b=>b.onclick=()=>{
    if(!condition)return;
    industry=null;field.value="";scope.value="all";selectedPool="";
    if(factor)factor.value="";
    condition.value=b.dataset.recap;
    if(!condition.value)return;
    resetList();$("receipt-total").scrollIntoView({block:"center"});
  });
  box.querySelectorAll("[data-linked]").forEach(b=>b.onclick=()=>{
    applyJump({query:b.dataset.linked,industry:b.dataset.linked});
  });
  box.querySelectorAll("[data-ind]").forEach(b=>b.onclick=()=>{
    const name=groups[Number(b.dataset.ind)].name;
    applyJump({query:name,industry:name});
  });
  for(const [id,delta] of [["receipt-prev",-size],["receipt-next",size]])$(id).onclick=()=>{
    start+=delta;show();$("receipt-total").scrollIntoView({block:"center"});
  };
  list.saveSelection=()=>{
    receiptReturn={page,day:m.day,start,industry,query:field.value,scope:scope.value,
      sort:sort.value,factor:factor?.value,selectedPool,condition:condition?.value,
      code:list.querySelector("details[open] strong")?.textContent.split(" · ").at(-1)};
  };
  const saved=receiptReturn?.day&&receiptReturn.day!==m.day?null:receiptReturn;
  receiptReturn=null;
  if(saved?.page===page){
    if(saved.selectedPool===""||saved.selectedPool==="hits"||(/^\d+$/.test(saved.selectedPool)&&pools[saved.selectedPool]))selectedPool=saved.selectedPool;
    industry=saved.industry;field.value=saved.query;
    scope.value=saved.scope;sort.value=saved.sort;
    if(factor)factor.value=saved.factor||"";
    if(page==="lookup")field.dispatchEvent(new Event("input"));
    start=saved.start;
    if(condition)condition.value=saved.condition||"";
  }
  if(deskJump?.page===page){const jump=deskJump;deskJump=null;applyJump(jump);return}
  show();
  if(saved?.page===page){
    const item=[...list.querySelectorAll("details")].find(el=>el.querySelector("summary").textContent.includes(saved.code));
    if(item){item.open=true;item.scrollIntoView({block:"center"});}
    else if(saved.at)$("receipt-total").scrollIntoView({block:"center"});
  }
}

async function detailWatch(button,code){
  function update(prefs){
    const selected=prefs.codes.includes(code);
    button.textContent=selected?"移出研究自选":"加入研究自选";
    button.disabled=!prefs.editable;
    button.onclick=()=>{
      button.disabled=true;
      savingWatch=savingWatch.then(async()=>{
        const res=await sendAccess("research-watch",{code,selected:!selected});
        if(res.status===401)return leaveWorkspace();
        if(!res.ok)throw Error();
        update(await res.json());
      }).catch(()=>{button.textContent="保存未确认，请刷新核对"});
    };
  }
  try{update(await readResearchWatch())}catch{button.textContent="研究自选读取失败"}
}

function bollReview(m){
  if(m?.boll_error)return "<p>布林威廉回测与当前原件或方案不符，已隔离，需重新核对本机研究摘要。</p>";
  const b=m?.boll;
  if(!b)return "";
  const pct=v=>Number.isFinite(v)?v.toFixed(2)+"%":"待核";
  const period=x=>{
    const p=x.path;
    const start=`第 ${x.h} 日退出 · ${esc(x.start)} 至 ${esc(x.end)} · ${x.count} 条`;
    if(!p)return `<p>${start} · ${x.missing} 条缺后验，整段不估计</p>`;
    const prefix=`${start} · 全部命中均值 ${x.count?pct(x.mean):"无命中"} · 固定网格有样本 ${p.invested}/${p.windows} 窗`;
    if(!p.paths)return `<p>${prefix} · 无可估路径</p>`;
    const tests=p.controls.map((a,j)=>esc(b.plan.labels[j+4])+" "+(a?.adjusted_sign_p==null?"不可比":a.adjusted_sign_p.toFixed(3)));
    return `<p>${prefix} · ${p.positions} 股次<br>${p.paths.map((r,i)=>(i?b.plan.drag_bps[i-1]+" 基点情景":"毛")+
      "累计 "+pct(r.compounded_pct)+"，最大回撤 "+pct(r.max_drawdown_pct)).join("<br>")}
      ${tests.length?"<br>相对对照的校正概率 · "+tests.join(" ／ "):""}</p>`;
  };
  return `<section data-card-id="boll-review"><h3>布林威廉 · 四版历史回测</h3>
    <p>研究观察 · 截至 ${esc(b.day)} · ${esc(b.at.slice(0,19).replace("T"," "))} 北京时间复算。两源重合 ${b.shared} 股，分别统计。</p>
    <p>前 60 根预热。逐版展开核对两段表现。缺真实费率、复权链、点时名册、冻结入选和可成交证据，未验证实盘收益，未改正式策略。</p>
    <details><summary>公式、成本与防过拟合口径</summary>
      <p>1.0 看布林相对位置上穿带宽线、柱不降且排除前三收连降。2.0 加 60 日均线上行且收盘在线上。新版加 20 日均线上行、收盘在线上及威廉三日均值低于 0.8 且下降。波段看柱升、快线在信号线上，上穿零线或中线，中线另需能量潮确认。</p>
      <p>逐版全程按各自预热。对照只取六项共同可判的同股同日，重叠取交集除以并集。按交易日对半切分，跨界标签丢弃。信号次日收盘至第 2 或 5 日收盘，用未复权价格。逐条均值有重叠，不作复利。</p>
      <p>每段从首日每隔 3 或 6 日取样，组内等权，空窗留现金。回撤只计各窗结算点。每个有样本窗口扣 10 或 30 基点仅为往返压力假设，实际佣金、税费、滑点未核。校正概率来自毛路径单侧符号检验，按 64 项比较校正。窗口少、可能相关，无独立未见样本。</p>
    </details>
    ${b.results.map(s=>`<h4>${s.source==="tdx"?"通达信":"扶摇"} · ${s.usable}/${s.requested} 股 · ${s.bars} 根</h4>
      <p>${s.source==="tdx"?"全日股数口径未核，中线需要能量潮时留空。":"末条时刻未核，截去尾段 "+s.cut+" 根。"}共同可判 ${s.common} 股日，预热后排除 ${s.excluded} 股日。</p>
      ${s.stats.map((a,k)=>`<details class="check"><summary>${k<4?"候选":"原形态对照"} · ${esc(a.name)} · 共同样本命中 ${a.hits}</summary>
        ${k<4?`<p>全程命中 ${a.all_hits} / 可判 ${a.ready} 股日。与其他公式重叠</p>
          <p>${a.overlap.map(([n,u],j)=>j===k?"":esc(b.plan.labels[j])+" "+(u?n+"/"+u+"（"+pct(100*n/u)+"）":"并集为空")).filter(Boolean).join(" · ")}</p>`:""}
        ${a.periods.map(period).join("")}</details>`).join("")}`).join("")}</section>`;
}

function relayHistory(box,m){
  if(m?.relay_archive_error){box.insertAdjacentHTML("afterbegin","<p>接力归档失败，需核对同日原件、版本及私有存储。未替换原判。</p>");return}
  if(!m?.relay_days?.length)return;
  const part=document.createElement("details");
  part.className="check";part.dataset.cardId="relay-history";
  part.innerHTML=`<summary>跨日复核 · ${m.relay_days.length} 日首板和二板 · 后 1 / 5 / 10 日</summary>
    <p>扶摇原报母榜，未复权相邻交易日。按原日收盘比较。未观察到推送、成交或适用前收时，仅供研究。服务运行中每分钟检查本地版本，不发网络采集请求。</p>
    <div class="periods"><select aria-label="接力归档日">${m.relay_days.map(x=>`<option>${esc(x.day)}</option>`).join("")}</select>
    <input type="search" aria-label="回看接力证券" placeholder="名称或代码" maxlength="32"><button>查找</button></div>
    <div data-sum></div><div data-rows></div><div class="periods"><button>前一页</button><button>后一页</button></div>`;
  box.prepend(part);
  const days=part.querySelector("select"),q=part.querySelector("input"),rows=part.querySelector("[data-rows]");
  const [find,prev,next]=part.querySelectorAll("button");
  let cursor=0,serial=0;
  const viewKey="ts-relay-view-"+section;
  try{
    const old=JSON.parse(sessionStorage.getItem(viewKey));
    if(old?.until&&old.until===accessState.expires_at&&m.relay_days.some(x=>x.day===old.day)&&
      typeof old.query==="string"&&old.query.length<=32&&Number.isSafeInteger(old.start)&&
      old.start>=0&&old.start<=100000&&old.start%15===0){
      days.value=old.day;q.value=old.query;cursor=old.start;
    }
  }catch{}
  async function draw(start){
    const id=++serial,day=days.value,r=m.relay_days.find(x=>x.day===day);
    const args=new URLSearchParams({day,query:q.value.trim(),start});
    part.querySelector("[data-sum]").innerHTML=`<p>原报首板及二板 ${r.total} 股 · ${r.known?"互证晋级 "+r.continued+"/"+r.known+" · 待核 "+(r.total-r.known):"次日延续待核"} · ${r.sample_count?"快照样本延续 "+r.sample_up+"/"+r.sample_count+"，前收快照无日期，不判晋级或失败":"无可比快照样本"} · ${r.plan?"研究快照保存于 "+esc(stamp(r.plan)):"无当日冻结优选，不倒填"}<br>${Object.entries(r.counts).map(([k,c])=>"后 "+k+" 日 · 涨 "+c.up+" 平 "+c.flat+" 跌 "+c.down+" 待到期 "+c.pending+" 缺证 "+c.missing).join("<br>")}</p>`;
    rows.textContent="读取归档…";prev.disabled=next.disabled=true;
    try{
      const res=await apiFetch("/api/relay-history?"+args,{cache:"no-store"});
      const data=await res.json();
      if(id!==serial)return;
      if(!res.ok||data.generation!==m.generation||data.day!==day)throw Error();
      if(start>=data.total&&start)return draw(0);
      try{sessionStorage.setItem(viewKey,JSON.stringify({until:accessState.expires_at,day,query:args.get("query"),start}))}catch{}
      cursor=start;prev.disabled=!start;next.disabled=start+15>=data.total;
      rows.innerHTML=`<p>专题实收 ${esc(stamp(data.received))} · 匹配 ${data.total} 只 · ${data.total?start+1:0}–${start+data.rows.length}</p>`+
        data.rows.map(x=>`<details><summary>${esc(x.name)} · ${esc(x.code)} · ${x.level} 板 · 收 ${esc(x.price)} · ${x.continued==null?"次日资格、前收、限价或价格互证待核":x.continued?"互证晋级":"互证未晋级"}</summary>
        <p>${x.sample==null?"无可比历史快照":(x.sample?"历史样本连续上榜":"历史样本未连续上榜")+" · 前收快照缺日期"} · 次日高开概率暂不可估</p>
        <p>原报归因 ${esc(x.reason||"待核")} · ${esc(x.state||"无冻结分档")} ${x.rank?"观察顺位 "+x.rank:""} ${esc(x.why.join(" ／ "))}</p>
        ${[1,5,10].map(k=>{const a=x.results[k];return a?`<p>后 ${k} 日 · ${esc(a.day)} · 开 ${a.opening} 高 ${a.high} 低 ${a.low} 收 ${a.close} · 较原收 ${moodPct(a.move)}</p>`:`<p>后 ${k} 日 · ${r.counts[k].pending?"待到期":"名称或连续同价日线缺证"}</p>`}).join("")}
        <small>最高价不是可实现收益。验证交易费用和买入后最早可卖日须使用正式学习档案。</small></details>`).join("");
    }catch{if(id===serial)rows.textContent="本机归档已变化或不可用，请刷新核对。"}
  }
  part.ontoggle=()=>{if(part.open&&!serial)draw(cursor)};
  days.onchange=find.onclick=()=>draw(0);
  q.onkeydown=e=>{if(e.key==="Enter")draw(0)};
  prev.onclick=()=>draw(cursor-15);next.onclick=()=>draw(cursor+15);
}
