"use strict";
// UI samples stay in this tab. No user, security or market data is recorded.
const viewSamples={read:[],render:[],first_paint:[],home_ready:[]};
let operationRequest;

// The browser can deliver the first paint entry after the first render callback.
if(typeof PerformanceObserver!=="undefined"&&PerformanceObserver.supportedEntryTypes?.includes("paint")){
  const paintObserver=new PerformanceObserver(entries=>{
    const first=entries.getEntriesByName("first-contentful-paint","paint")[0];
    if(first){
      if(!viewSamples.first_paint.length)viewSamples.first_paint.push(first.startTime);
      paintObserver.disconnect();
    }
  });
  paintObserver.observe({type:"paint",buffered:true});
}

function noteReading(start,received,request,showingHome){
  if(document.hidden||request.signal.aborted)return;
  const add=(stage,value)=>{
    const samples=viewSamples[stage];
    if(Number.isFinite(value)&&value>=0)samples.push(value);
    if(samples.length>256)samples.shift();
  };
  add("read",received-start);
  const area=$("workspace-view");
  const marker=area.firstElementChild, stage=section;
  requestAnimationFrame(()=>requestAnimationFrame(()=>{
    if(document.hidden||request.signal.aborted||stage!==section||marker!==area.firstElementChild)return;
    const now=performance.now();
    if(showingHome&&run&&marker){
      add("render",now-received);
      if(!viewSamples.home_ready.length)add("home_ready",now-start);
    }
    const paint=performance.getEntriesByName("first-contentful-paint","paint")[0];
    if(paint&&!viewSamples.first_paint.length)add("first_paint",paint.startTime);
  }));
}

function tabTiming(samples){
  const ordered=samples.slice().sort((a,b)=>a-b);
  function rank(p){return ordered[Math.ceil(p*ordered.length)-1];}
  return {count:ordered.length,p50_ms:rank(.5),p95_ms:rank(.95),
    over_1s_ratio:ordered.length?ordered.filter(v=>v>1000).length/ordered.length:null};
}

function scheduleSummary(schedule){
  if(!schedule)return "";
  const stateLabel=(values,key)=>typeof key==="string"&&Object.hasOwn(values,key)?values[key]:"状态待核";
  const time=value=>{
    if(typeof value!=="string"||!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)
        ||!Number.isFinite(Date.parse(value)))return "待核";
    return esc(stamp(new Date(value).toISOString()).split(".")[0]);
  };
  const process=stateLabel({running:"运行中",stopping:"正在停止",stopped:"已停止",
    failed:"运行失败",unknown:"状态待核"},schedule.state);
  const common={waiting:"等待任务时点",closed:"休市",pause:"暂停",finished:"本轮结束",
    capacity:"可用空间不足",conflict:"证据冲突，暂停处理",timeout:"请求超时",rate_limit:"请求限流",
    unavailable:"来源不可用",rejected:"核验未通过",failed:"任务失败",partial:"缺证，待补齐"};
  const labels={
    briefs:["市场情报",{observed:"收到观察回执，未解除公告风险"}],
    observation:["隔离观察",{observed:"收到本机价量，缺逐股源时",partial:"观察覆盖不足"}],
    session:["盘中观测",{prepared:"盘前准备完成",observed:"仅观察",partial:"部分缺证，仅观察"}],
    close:["选股与复盘",{new:"已冻结",resume:"续跑后已冻结",complete:"已核对原冻结记录"}],
    events:["公告",{events:"已核对本批回包，覆盖待核",partial:"缺少关联依据"}],
    study:["学习日报",{new:"已留档",complete:"已核对原报告"}]
  };
  const closeStages={context:"交易日历和证券名册",archive:"收盘许可与已有记录",
    daily:"日线行情原件",daily_inputs:"日线补充资料与发布凭据",reference:"独立核价",
    decision:"收盘核验、选股与留档"};
  const jobs=Object.entries(labels).map(([key,[name,states]])=>{
    const job=schedule.jobs?.[key];
    if(!job)return "";
    const stage=key==="close"&&typeof job.stage==="string"&&Object.hasOwn(closeStages,job.stage)
      ?" · "+closeStages[job.stage]:"";
    return `<p>${name}${stage} · ${stateLabel({...common,...states},job.state)}<br><small class="muted">${time(job.at)}</small></p>`;
  }).join("");
  const running=schedule.state==="running";
  const condition=running&&schedule.condition?stateLabel({
    capacity:"可用空间不足，采集已暂停。请释放空间，调度将自动复查。",
    closed:"当日休市，行情采集暂停。",pause:"等待下一交易时段。",
    waiting:"等待收盘核对时刻。",finished:"当日盘中采集已结束。"
  },schedule.condition):"";
  return `<h3>后台调度 · ${process}</h3>
    ${condition?`<p class="${schedule.condition==="capacity"?"capacity-alert":"muted"}">${condition}</p>`:""}
    <p class="muted">北京时间 · 最近核对 ${time(schedule.checked_at)}
    ${running?"<br>下次检查 "+time(schedule.next_at):""}</p>
    ${jobs?"<small>最近任务记录</small>"+jobs:condition?"":`<p>${running?"等待任务":"暂无可核对的任务记录"}</p>`}`;
}

function operationSummary(report){
  const {batches:b,coverage:c,stages:s,capacity:disk}=report;
  const count=v=>v==null?"待测":String(v);
  const durations={load:"读取文件",analyze:"日线核验与规则",archive:"池与留档事务",
    session:"盘中核验与入库",source_age:"观测时源端年龄",source_to_receive:"源端到实收",
    focus_interval:"重点实收间隔",clock_offset:"时钟偏差",
    source_to_decision:"通知原件至判定",decision_to_queue:"判定至待审入队",
    queue_to_dispatch:"入队至派发（含人工）",dispatch_to_gateway:"派发至网关受理",
    gateway_to_confirmation:"受理至本人核对（含人工）"};
  const browser={read:"读取批次",render:"首页数据渲染",home_ready:"首次读取至首页可见",first_paint:"浏览器首次内容绘制"};
  const table=(labels,data)=>`<table><thead><tr><th>阶段</th><th>次数</th><th>P50</th><th>P95</th><th>超 1 秒</th></tr></thead>
    <tbody>${Object.entries(labels).map(([key,name])=>{
      const t=data[key];
      return t?.count?`<tr><td>${name}</td><td>${t.count}</td><td>${t.p50_ms.toFixed(1)}</td>
        <td>${t.p95_ms.toFixed(1)}</td><td>${(100*t.over_1s_ratio).toFixed(1)}%</td></tr>`:
        `<tr><td>${name}</td><td colspan="4" class="muted">暂无实测</td></tr>`;
    }).join("")}</tbody></table>`;
  const measurements=Object.fromEntries(Object.entries(viewSamples).map(([k,v])=>[k,tabTiming(v)]));
  const format=n=>n<1048576?n+" 字节":n>=1073741824?(n/1073741824).toFixed(2)+" GiB":(n/1048576).toFixed(2)+" MiB";
  const batch=`<p>已留档 ${b.completed} 批 · 已重试 ${b.resumed} 批 · 待完成 ${b.unfinished} 批</p>
    <p class="muted">${b.last_as_of?"最近判定 "+esc(stamp(b.last_as_of)):"暂无完成的判定"}
    ${b.unfinished?"。请核对中断批次的原件、时效和许可，复用原批号续跑。":""}</p>
    ${b.pending.map(gap=>`<p>${gap.kind==="run"?"日线":"盘中"} · ${esc(stamp(gap.as_of))} · 已尝试 ${gap.attempts} 次</p>`).join("")}`;
  const capacityText=disk?`<p>业务库 ${format(disk.database_bytes)} · 可用 ${format(disk.free_bytes)}</p>
    ${disk.enough===false?`<p class="capacity-alert">空间不足，低于所需 ${format(disk.required_bytes)}。</p>`:
      disk.enough===true?`<p class="muted">达到指定容量 ${format(disk.required_bytes)}。</p>`:
      '<p class="muted">未指定可用容量下限。</p>'}`:"";
  const label=({historical:"历史回放",intraday:"当日盘中",synthetic:"合成样例"})[report.mode]||"未取得观测";
  return scheduleSummary(report.schedule)+batch+capacityText+`<h3>盘中接收 · ${label}</h3>
    <p>${report.unavailable?esc(report.unavailable):c.roster==null?"无可核对的盘中观测":
      `名册 ${c.roster} 只，报价可见 ${count(c.available)}，失败 ${count(c.failed)}。观测时近十分钟内有效 ${count(c.received_10m)} 只，重点 ${count(c.focus_received)} / ${count(c.focus)}。`}</p>
    <p class="muted">${marketWindow(c.market)} ${report.clock_state?esc(report.clock_state)+"。":""}本人核对用时含人工操作，不推算实际送达延迟。</p>
    <h3>本机与观测 · 毫秒</h3>${table(durations,s)}
    <h3>本页 · 毫秒</h3>${table(browser,measurements)}
    <p class="muted">P50 和 P95 为按耗时从小到大排列的第 50 和 95 百分位。本页每项最多保留最近 256 次，关闭页面后清除。</p>`;
}

async function loadOperations(){
  const request=new AbortController();
  operationRequest?.abort();
  operationRequest=request;
  const node=$("operation-report");
  node.textContent="正在核对本机状态…";
  try{
    const response=await apiFetch("/api/operations",{cache:"no-store",signal:request.signal});
    if(!response.ok)throw Error();
    const report=await response.json();
    if(!request.signal.aborted)node.innerHTML=operationSummary(report);
  }catch{
    if(!request.signal.aborted)node.textContent="未能核对本机运行状态，请检查留档和可用空间。";
  }
}
document.addEventListener("DOMContentLoaded",()=>{
  $("maintenance").ontoggle=()=>{
    if($("maintenance").open)loadOperations();
    else operationRequest?.abort();
  };
  $("refresh-report").onclick=loadOperations;
  $("device-dialog").addEventListener("close",()=>{
    operationRequest?.abort();
    $("maintenance").open=false;
    $("operation-report").replaceChildren();
  });
});

async function deskClock(node,tape){
  if(!node)return;
  try{
    const res=await apiFetch("/api/operations?view=schedule",{cache:"no-store"});
    if(!res.ok)throw Error();
    node.health=await res.json();
    paintDeskTape(node,node.id==="session-clock"?tape:$("pulse")?.deskTape);
  }catch{node.textContent="调度状态读取故障 · 无法确认下次取数"}
}
function paintDeskTape(node,tape){
  if(!node.isConnected)return;
  clearTimeout(node.tick);
  const liveNode=$("desk-live");
  if(liveNode){
    const rows=tape?.rows||[];
    const describe=fn=>rows.filter(fn).slice(0,3).map(r=>r.name).join("、")||"本批暂无可展示记录";
    liveNode.textContent=rows.length?"盘中核对 "+stamp(tape.checked_at)+" · "+
      (tape.mode==="intraday"?"核对时正式信号":"留档回看")+" "+describe(r=>r.formal)+" · 风险 "+describe(r=>r.risk_stop||r.event_hold):tape?.unavailable||"";
  }
  if(!node.health)return;
  const {schedule:s,closed_day:closed}=node.health;
  const liveMood=$("mood-live");
  if(liveMood){
    const rows=tape?.rows||[], m=tape?.coverage?.market;
    const ok=!closed&&tape?.mode==="intraday"&&tape.time_proof?.valid&&!tape.awaitingRefresh;
    const full=ok&&m?.valid&&!m.absent&&!m.outside&&rows.length&&rows.length===m.total&&
      rows.every(r=>(r.quote_timely||r.timely)&&r.kind==="trade"&&r.pct!=null&&Number.isFinite(Number(r.pct)));
    const v=full?rows.map(r=>Number(r.pct)).sort((a,b)=>a-b):[];
    const mid=v.length?(v[Math.floor(v.length/2)]+v[Math.floor((v.length-1)/2)])/2:null;
    const prep=tape?.morning;
    const matched=ok?rows.filter(r=>r.auction?.matched&&r.auction.matched.source_time).length:0;
    liveMood.textContent=closed?"休市 · 上列仅为历史样本":ok?
      tape.phase+" · "+stamp(tape.checked_at)+(matched?" · 有撮合记录 "+matched+" 只":"")+(full?" · 同钟 "+v.length+" 只，中位 "+mid.toFixed(2)+"%":" · 缺同钟全量成交")+
      (rows.some(r=>r.risk_stop)?" · 有风险拦截":" · 接力待核"):prep?.previous?"盘前留档 "+prep.day+" · 前日 "+prep.previous+" 冻结环境 "+(prep.regime||"待核"):"当前阶段缺有效同钟观测";
  }
  const status={closed:"休市",pause:"暂停",stopping:"正在停止",stopped:"已停止",capacity:"容量不足暂停",
    unknown:"状态待核",finished:"已结束",failed:"故障",rate_limit:"限流",timeout:"超时",unavailable:"来源不可用",
    conflict:"证据冲突",waiting:"等待排期",rejected:"核验未通过",running:"调度运行中"};
  const job=s?.jobs?.session?.state;
  const plan=tape?.refresh;
  const state=[closed?"休市":tape?.mode==="intraday"?tape.phase:"交易阶段待核",tape?.unavailable,tape?.awaitingRefresh?"已过期":"",s?status[s.state]:"未见调度",status[s?.condition],status[job],
    ...new Set(plan?.backoff?.map(e=>status[e.reason]||"退避暂停"))].filter(Boolean);
  const active=!closed&&s?.state==="running"&&!s.condition&&["observed","partial"].includes(job)&&
    tape?.mode==="intraday"&&tape.time_proof?.valid&&!tape.awaitingRefresh&&!plan?.backoff?.length&&
    Number.isFinite(Date.parse(tape.checked_at))&&Number.isFinite(Date.parse(s.next_at));
  const receipts=(tape?.rows||[]).filter(r=>r.price!=null&&r.received_time&&r.timely)
    .map(r=>Date.parse(r.received_time)).filter(Number.isFinite);
  const last=receipts.length?stamp(new Date(Math.max(...receipts)).toISOString()):"未核到有效实收";
  function tick(){
    if(!node.isConnected)return;
    let ticking=false;
    function lane(key){
      if(!active||Date.parse(s.next_at)<Date.now())return "未确认排期";
      if(plan?.batches?.some(b=>b.lane===key))return "已到核对窗口";
      const at=plan?.eligible_at?.[key];
      if(!at||!Number.isFinite(Date.parse(at)))return "未确认排期";
      const left=Math.ceil((Date.parse(at)-Date.now())/1000);
      if(left<=0)return "已到期，等新回执";
      ticking=true;
      return clock(at)+"（"+left+" 秒）";
    }
    node.textContent=[...new Set(state)].join(" · ")+"　盘中 "+last+"｜下次可刷新 · 全市场 "+lane("market")+"　重点股 "+lane("focus");
    if(ticking)node.tick=setTimeout(tick,1000);
  }
  tick();
}

function healthLines(m,tape,health,now){
  const at=v=>Number.isFinite(Date.parse(v))?stamp(v):"未记录";
  const states={closed:"休市",waiting:"等待排期",conflict:"证据冲突",timeout:"超时",rate_limit:"限流",
    unavailable:"来源不可用",rejected:"核验失败",prepared:"已准备",observed:"有观测",partial:"部分覆盖",
    new:"已生成",resume:"恢复处理",complete:"已完成",events:"有事件",running:"运行中",pause:"暂停",
    stopped:"已停止",stopping:"正在停止",capacity:"容量不足",finished:"已结束",failed:"故障",
    zero_fields:"空字段",archive:"竞价资料已归档",unknown:"状态待核"};
  const labels={briefs:"市场情报",observation:"隔离观察",session:"盘中",close:"收盘",events:"事件",study:"学习"};
  const stages={context:"市场环境",archive:"留档",daily:"日线",daily_inputs:"日线输入",reference:"独立核价",decision:"原判"};
  const s=health?.schedule, live=tape?.mode==="intraday"&&!tape.unavailable?tape:null;
  const lines=[health?(health.closed_day?"休市 · ":"")+(s?states[s.state]||"调度待核":"未见调度")+
      (s?.condition?" · "+(states[s.condition]||"状态待核"):""):"调度状态读取失败"];
  for(const [key,j] of Object.entries(s?.jobs||{})){
    if(labels[key])lines.push(labels[key]+" · "+(states[j.state]||"状态待核")+" · "+at(j.at)+(stages[j.stage]?" · "+stages[j.stage]:""));
  }
  const active=!health?.closed_day&&s?.state==="running"&&!s.condition&&Date.parse(s.next_at)>now&&
    ["observed","partial"].includes(s.jobs?.session?.state)&&live?.time_proof?.valid&&!live.awaitingRefresh&&!live.refresh?.backoff?.length;
  const lane=k=>active&&!live.refresh?.batches?.some(b=>b.lane===k)&&Date.parse(live.refresh?.eligible_at?.[k])>now?at(live.refresh.eligible_at[k]):"排期待核";
  lines.push("下次可核窗口 · 全市场 "+lane("market")+" · 重点股 "+lane("focus"));
  if(m?.mode==="historical_receipts"){
    const dates=m.indexes.map(i=>Date.parse(i.received)).filter(Number.isFinite);
    lines.push(m.day+" 历史原件 · 非在线连通测试",
      "同花顺扶摇 · 指数 "+m.indexes.length+" 个 · 最近实收 "+(dates.length?stamp(new Date(Math.max(...dates)).toISOString()):"未记录"),
      "通达信 · 成交 "+m.stats.accepted+" / "+m.rows.length+" 只 · 行业指数 "+(m.sectors?.length??"待核")+" · 实收时刻缺证");
  }else lines.push("历史原件未载入，指数和个股覆盖待核。");
  lines.push(live?"盘中快照 · 核对时刻 "+at(live.checked_at)+" · 仅统计当批有效回执":tape?.unavailable||"无正式盘中回执，延迟和限流状态待核");
  const routes=new Map(), recent=live?.last_refresh;
  function group(name){
    if(!routes.has(name))routes.set(name,{ids:new Set(),delays:[],alerts:[],last:null});
    return routes.get(name);
  }
  for(const c of Object.values(recent?.circuits||{})){
    if(c.source)group(c.source).alerts.push(c.state+(c.reason?" · "+(states[c.reason]||"异常待核")+" 连续 "+c.consecutive+" 次":""));
  }
  for(const r of live?.rows||[]){
    if(!r.source)continue;
    const g=group(r.source), received=Date.parse(r.received_time), source=Date.parse(r.source_time);
    if(!live.time_proof?.valid||!r.timely||r.price==null||!r.entity_id||!(source<=received&&received<=Date.parse(live.checked_at)))continue;
    g.ids.add(r.entity_id);
    g.last=Math.max(g.last||0,received);
    g.delays.push(received-source);
  }
  for(const [name,g] of routes){
    lines.push(name+" · "+(g.last?"核时有效 "+g.ids.size+" 只 · 最近实收 "+stamp(new Date(g.last).toISOString())+
      " · 最慢源到接收 "+Math.max(...g.delays)+" 毫秒":"本批无可核有效实收")+(g.alerts.length?" · "+g.alerts.join(" / "):" · 限流状态待核"));
  }
  for(const name of ["同花顺扶摇","通达信","TickFlow","AShareAPI"]){
    if(!routes.has(name))lines.push(name+" · 缺同名盘中回执，未推断接口状态");
  }
  lines.push("独立核价、资金与公告须另核原件。日 K 长期保留，本页不清理缓存。");
  return lines;
}
async function sourceHealth(){
  const box=$("source-health"), request=new AbortController();
  box.request?.abort();box.request=request;
  box.textContent="正在核对本机留档与调度…";
  const binding=$("binding-state");
  binding.textContent="核对本人绑定…";
  read("/api/notice-binding").then(v=>{
    if(request.signal.aborted||exiting)return;
    const names={bound:"绑定有效",paused:"已暂停",expired:"已过期",unbound:"未见绑定"};
    binding.textContent="本机 · "+(names[v.state]||"状态待核")+(v.valid_until?
      " · 有效至 "+stamp(v.valid_until)+" · 每日上限 "+v.daily_limit:"")+"。绑定状态不代表正在发送，其他机器状态未核。";
  }).catch(()=>{if(!request.signal.aborted)binding.textContent="绑定状态读取失败，不推断发送权限。"});
  async function read(url,signal=request.signal){
    const res=await apiFetch(url,{cache:"no-store",signal});
    if(!res.ok)throw Error();
    return res.json();
  }
  if(!receiptData)receiptData=read("/api/history-market",null).catch(e=>{receiptData=null;throw e});
  const [market,tape,schedule,news,obs]=await Promise.allSettled([receiptData,read("/api/session"),read("/api/operations?view=schedule"),read("/api/market-news"),read("/api/local-observation")]);
  if(request.signal.aborted||exiting||accessState?.state!=="paired")return;
  const lines=healthLines(market.value,tape.status==="rejected"?{unavailable:"本机盘中回执读取故障"}:tape.value,schedule.value,Date.now());
  if(obs.value?.primary){
    const job=schedule.value?.schedule;
    const active=job?.state==="running"&&job.jobs?.observation&&Date.parse(job.next_at)>Date.now();
    lines.unshift(active?"私有观察 · 下次进程检查 "+stamp(job.next_at)+"（非保证取数时间）":
      "私有观察 · 未见有效后续排期。仅本人在本机使用 TS-Auto.cmd 核准，已运行时不要重复启动。");
    const planned=obs.value.planned_open;
    if(planned)lines.push("下个完整观察日计划（北京） · "+stamp(planned.scope)+" 留范围 · "+
      stamp(planned.auction)+" 竞价观察 · "+stamp(planned.focus)+" 重点价量与低频分布。计划不代表已启动或已成交。");
    lines.push("重点价量与低频市场分布分开采集，分布不覆盖全市场逐股行情，无等效备用，暂停正式信号。");
    for(const [key,label] of [["primary","通达信 · 本机重点价量（无逐股源时）"],["breadth_hint","AShareAPI · 低频涨跌分布"]]){
      const x=obs.value[key];
      lines.push(label+" · "+(x.status||"未收到观察回执")+(x.attempt?" · 尝试 "+stamp(x.attempt):"")+
        (x.received?" · 最近校验 "+stamp(x.received)+" · "+x.count+" 条 · 请求耗时 "+x.elapsed_ms+" 毫秒":"")+
        " · "+(x.day||"本机每日")+" 请求预算 "+x.used+"/"+x.limit+"，供应商余额未知"+(x.paused?" · 上游暂停":x.retry?" · 上游重试限制截至 "+stamp(x.retry):""));
    }
    lines.push("扶摇、TickFlow · 持续免费额度或许可待核，自动观察停用。无有效核价时暂停正式判断。");
  }
  lines.push(...localSupply(market.value,news.value));
  box.replaceChildren(...lines.map(line=>{const p=document.createElement("p");p.textContent=line;return p;}));
}


function localSupply(m,news){
  const lines=[];
  if(m?.stats){
    const l=m.cycle?.series?.at(-1)?.limits, p=m.prior_evidence?.counts, f=m.field_evidence?.counts;
    lines.push("历史批次 "+m.day+(m.stale?" · 更新失败，仍是旧版":"")+" · 日线 "+m.stats.pages+" 页 · "+Object.entries(m.stats.counts).map(([k,n])=>k+" "+n).join("，"));
    lines.push("同日名册 · "+(Object.entries(m.status_evidence?.counts||{}).map(([k,n])=>k+" "+n).join("，")||"未覆盖"));
    lines.push("通达信扩展 · 市值换手 "+(f?.["市值换手"]??"待核")+" · 资金字段报零待核 "+(f?.["资金零值待核"]??"待核")+" · 可对照限价 "+(l?.valid??"待核"));
    lines.push("快照前收 "+(p?.["快照前收"]??"待核")+" · 与前次收盘不同 "+(p?.["不同于前次收盘"]??"待核")+" · 缺快照日期，不作适用前收或独立核价");
    lines.push("历史研究 "+(m.scan?.count??"未运行")+" 只 · 逐日复盘 "+(m.scan?.reviews??"待核")+" 条 · 不能证明正式入选与真实收益");
  }
  if(!news)return lines.concat("市场情报回执不可读，未推断授权或连通状态");
  for(const [kind,label] of Object.entries(briefOrigins)){
    const r=news.receipts.find(t=>t.kind===kind);
    lines.push("扶摇"+label+" · "+(r?"实收 "+stamp(r.received)+(r.first_receipt&&r.first_receipt!==r.received?" · 相同回包初收 "+stamp(r.first_receipt):"")+" · 返回 "+r.count+" · 采用 "+r.accepted+
      " · 超量未采用 "+r.excess+" · 异常 "+Object.values(r.errors).reduce((a,b)=>a+b,0):"暂无成功回执"));
  }
  lines.push("上述为本机归档。未核持续订阅和本日剩余额度，单次回执不能解除公告风险。");
  return lines;
}
