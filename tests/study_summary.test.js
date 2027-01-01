"use strict";
const test=require("node:test"),assert=require("node:assert/strict");
const vm=require("node:vm"),fs=require("node:fs");
const app=fs.readFileSync("tianshu/app.js","utf8");
function view(){
  const nodes={},get=id=>nodes[id]??={replaceChildren(){}};
  const ctx=vm.createContext({document:{getElementById:get},Option:class{},signed:String,price:String});
  vm.runInContext(app.slice(0,app.indexOf("const price ="))+fs.readFileSync("tianshu/study.js","utf8"),ctx);
  return {ctx,get};
}
const day={trade_date:"2026-07-01",version:"v1",horizon:2};
const factor={...day,name:"原判",group:"原规则",state:"可比较",failures:[],folds:[],
  gain_pct:"1",stress_gain_pct:"0.5",positive_folds:2,valid_folds:2};
test("full period reasons override partial successes, all comparisons retained",()=>{
  const {ctx}=view();
  const factors=[factor,{...factor,positive_folds:1},{...factor,stress_gain_pct:"0"},
    {...factor,failures:["训练窗相关性去重","完整可比窗口不足"]},
    {...factor,failures:["<未成熟>"],completed:{gain_pct:"99"}},{...factor,stress_gain_pct:null}];
  const before=JSON.stringify(factors),html=ctx.studySummary(factors,[],day);
  assert.equal(JSON.stringify(factors),before);
  for(const tag of ["本期可观察 · 1","未超过基线 · 2","重复证据阻断 · 1","缺证或未成熟 · 2",
                     "完整可比窗口不足","&lt;未成熟&gt;","未留存收盘候选证据"])assert.ok(html.includes(tag),tag);
  assert.doesNotMatch(html,/<未成熟>|99/);
});
test("study entry switches versions and keeps candidate diagnostics separate",()=>{
  const {ctx,get}=view(),area={};
  const older={...day,version:"v0",horizon:3};
  const report={outcomes:{rows:[],counts:{}},evaluation:{daily:[older,day],factors:[factor]},
    settings:{},costs:{},candidates:[{...day,daily:[{...day,coverage:Array.from({length:8},(_,i)=>({measured:i}))}],
    failures:[],market:Array.from({length:5},()=>({net:"0",stress:null}))}]};
  ctx.showResearch(area,report);
  assert.ok(area.innerHTML.indexOf('id="study-summary"')<area.innerHTML.indexOf("本期样本变化"));
  const box=get("study-summary");
  assert.match(box.innerHTML,/有观测值 7 \/ 8/);
  assert.match(box.innerHTML,/跨日可核对 0 \/ 5/);
  assert.match(box.innerHTML,/本期可观察 · 1/);
  get("cohort").selectedIndex=1;
  get("cohort").onchange();
  assert.match(box.innerHTML,/暂无可评价/);
  assert.doesNotMatch(box.innerHTML,/本期可观察|有观测值/);
});
test("market groups follow the selected version and factor, suppress failed windows",()=>{
  const {ctx,get}=view();
  const rule={...factor,gain:"1",stress_gain:"-0.2",positive:1,valid:2,worst:"-1",best:"3",net:"2",control:"0"};
  const other={...factor,name:"研究乙",gain:null,failures:["<训练窗相关性去重>"]};
  const report={outcomes:{rows:[],counts:{}},evaluation:{daily:[day],factors:[factor,other]},
    settings:{},costs:{},regimes:[{...day,groups:[{name:"防守",total:4,factors:[rule,other]}]}]};
  ctx.showResearch({},report);
  assert.match(get("regime-view").innerHTML,/压力下未超过基线/);
  get("factor").selectedIndex=1;
  get("factor").onchange();
  assert.match(get("regime-view").innerHTML,/&lt;训练窗相关性去重&gt;/);
  assert.doesNotMatch(get("regime-view").innerHTML,/压力下未超过基线/);
  assert.match(ctx.regimeComparison(report.regimes,{...factor,version:"old"}),/不.*回填/);
});
test("original reasons keep the denominator and sorting preserves the selected snapshot",()=>{
  const {ctx,get}=view(),as_of=day.trade_date+"T15:10:00+08:00";
  const batch={...day,mode:"historical",as_of,rows:[]};
  const labels=["no_match","blocked","observe","eligible","no_match","no_match","observe","blocked","no_match"]
    .map((status,i)=>({...day,mode:batch.mode,as_of,status,name:"样本"+i,entity_id:"SH:stock:60000"+i,
      signal_id:"s"+i,snapshot_id:"p"+i,state:"mature",gross_pct:["-3","5","0","1","2",null,null,null,null][i],
      execution:"not_selected",price:"10",known_at:as_of}));
  Object.assign(labels[4],{adjusted:true,invalidated:true,invalidation_reason:"后续风险",invalidation_date:day.trade_date});
  Object.assign(labels[5],{state:"unknown",observed_pct:"9",reason:"权益待核"});
  Object.assign(labels[6],{state:"pending"});
  Object.assign(labels[7],{state:"unknown",delisted:true,reason:"退市"});
  Object.assign(labels[8],{state:"unknown",reason:"停牌"});
  batch.rows=labels.map(r=>({...r,reasons:["<原依据>","<原依据>","另一原因"]}));
  Object.assign(batch.rows[3],{status:"blocked",original_status:"eligible"});
  batch.rows[1].snapshot_id="different";
  const old={...batch,trade_date:"2026-06-30",rows:batch.rows.map(r=>({...r,reasons:["错日"]}))};
  const other={...batch,as_of:day.trade_date+"T16:00:00+08:00",rows:[{...batch.rows[0],signal_id:"other"}]};
  let opened;
  Object.assign(ctx,{runs:[old,other,batch],code:r=>r.entity_id,locateSignal:(mode,s)=>[batch,batch.rows.find(r=>r.signal_id===s)],
    openStock:(b,r)=>opened=r});
  const report={mode:batch.mode,outcomes:{rows:[...labels,{...labels[0],mode:"synthetic"},{...labels[0],horizon:3},
    {...labels[0],version:"other"},{...labels[0],trade_date:old.trade_date}],counts:{}},
    evaluation:{daily:[day],factors:[]},settings:{},costs:{}};
  const before=JSON.stringify(report);
  ctx.showResearch({},report);
  const summary=get("outcome-attribution").innerHTML,box=get("study-labels");
  assert.match(summary,/共 9 条/);
  assert.match(summary,/规则未达 · 4 条 · 上涨 1 · 持平 0 · 回落 1 · 待成熟 0 · 缺证 2/);
  assert.match(summary,/风险拦截 · 2 条 · 上涨 1/);
  assert.match(summary,/仅可观察的涨跌 1 条/);
  assert.match(summary,/&lt;原依据&gt;/);
  assert.doesNotMatch(summary,/错日|<原依据>/);
  assert.match(box.innerHTML,/仅观察 9%/);
  assert.match(box.innerHTML,/已核连续复权链/);
  assert.match(box.innerHTML,/失效|后续风险/);
  assert.match(box.innerHTML,/退市/);
  assert.match(box.innerHTML,/停牌/);
  assert.match(box.innerHTML,/data-sample="1" disabled/);
  get("outcome-status").value="no_match";
  const order=get("outcome-order");
  order.value="desc";order.onchange();
  assert.ok(box.innerHTML.indexOf("样本4")<box.innerHTML.indexOf("样本0"));
  assert.ok(box.innerHTML.indexOf("样本0")<box.innerHTML.indexOf("样本5"));
  assert.doesNotMatch(box.innerHTML,/样本1/);
  const click=()=>box.onclick({target:{closest:()=>({dataset:{sample:"4"}})}});
  click();assert.equal(opened,batch.rows[4]);
  opened=null;batch.rows[4].snapshot_id="wrong";click();assert.equal(opened,null);
  order.value="asc";order.onchange();
  assert.ok(box.innerHTML.indexOf("样本0")<box.innerHTML.indexOf("样本4"));
  assert.equal(JSON.stringify(report),before);
});
