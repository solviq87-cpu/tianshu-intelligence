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
  const format=n=>n>=1073741824?(n/1073741824).toFixed(2)+" GiB":(n/1048576).toFixed(2)+" MiB";
  const batch=`<p>已留档 ${b.completed} 批 · 已重试 ${b.resumed} 批 · 待完成 ${b.unfinished} 批</p>
    <p class="muted">${b.last_as_of?"最近判定 "+esc(stamp(b.last_as_of)):"暂无完成的判定"}
    ${b.unfinished?"。请核对中断批次的原件、时效和许可，复用原批号续跑。":""}</p>
    ${b.pending.map(gap=>`<p>${gap.kind==="run"?"日线":"盘中"} · ${esc(stamp(gap.as_of))} · 已尝试 ${gap.attempts} 次</p>`).join("")}`;
  const capacityText=disk?`<p>业务库 ${format(disk.database_bytes)} · 可用 ${format(disk.free_bytes)}</p>
    ${disk.enough===false?`<p class="capacity-alert">空间不足，低于所需 ${format(disk.required_bytes)}。</p>`:
      disk.enough===true?`<p class="muted">达到指定容量 ${format(disk.required_bytes)}。</p>`:
      '<p class="muted">未指定可用容量下限。</p>'}`:"";
  const label=({historical:"历史回放",intraday:"当日盘中",synthetic:"合成样例"})[report.mode]||"未取得观测";
  return batch+capacityText+`<h3>盘中接收 · ${label}</h3>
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
