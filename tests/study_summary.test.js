"use strict";
const test=require("node:test"),assert=require("node:assert/strict");
const vm=require("node:vm"),fs=require("node:fs");
const app=fs.readFileSync("tianshu/app.js","utf8");
function view(){
  const nodes={},get=id=>nodes[id]??={replaceChildren(){}};
  const ctx=vm.createContext({document:{getElementById:get},Option:class{},signed:String});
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
