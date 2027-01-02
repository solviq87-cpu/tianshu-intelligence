// Offline rendering checks; no DOM, network, archive, or account access.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const context = vm.createContext({esc: s => String(s).replaceAll("<", "&lt;")});
vm.runInContext(fs.readFileSync("tianshu/review.js", "utf8"), context);
const html = context.reviewRiskEvidence([
  ["市场", "clear", "同一理由"], ["板块", "unknown", "同一理由"],
  ["公告", "block", "<风险>"],
]);
assert.ok(html.includes("市场 · 通过 · 同一理由"));
assert.ok(html.includes("板块 · 资料不足 · 同一理由"));
assert.ok(html.includes("公告 · 拦截 · &lt;风险>"));
assert.ok(context.reviewPendingResearch({}).includes("原留档未记录"));
assert.equal(context.reviewPendingResearch({research_pending: []}), "");
const pending = context.reviewPendingResearch({research_pending: [
  {group: "趋势", name: "趋势轨道", reasons: ["缺近 20 日成交量"]},
]});
assert.ok(pending.includes("研究缺证 · 趋势 · 趋势轨道 · 缺近 20 日成交量"));
assert.ok(!pending.includes("0 分"));
for (const observed_hit of [true, false, null]) {
  const blocked = context.reviewPendingResearch({research_pending: [
    {group: "研究战法", name: "平台放量突破", reasons: ["硬风险否决"], risk_blocked: true, observed_hit},
  ]});
  assert.ok(blocked.includes("研究风险拦截 · 研究战法 · 平台放量突破"));
  assert.ok(!blocked.includes("研究缺证"));
  assert.ok(!blocked.includes("命中"));
}
console.log("Review evidence rendering checks passed");

assert.equal(context.reviewBreadth({up:1,down:0,flat:2}),"上涨 1 · 下跌 0 · 平盘 2");
assert.equal(context.reviewBreadth({summary:{up:0}}),"上涨 0 · 下跌 待核 · 平盘 待核");
context.code=r=>r.entity_id;
const rows=Array.from({length:5571},(_,i)=>({entity_id:"SZ:stock:"+i,name:"样本"+i,status:"no_match",
  limit_state:"触板未封",at_lower:false}));
rows[42]={...rows[42],limit_state:"炸板",board:{sealed:false,breaks:1}};
const groups=new Map();
const htmlGroups=context.boardReview({state:"已冻结",rows},groups);
assert(!htmlGroups.includes("data-review-stock"));
assert.deepEqual(Array.from(groups.get("炸板未封")),[42]);
assert.equal(groups.get("触板未封").length,5571);
const view={query:"",page:185,filter:"触板未封"};
assert.equal(context.reviewSlice(rows,view,groups).items.length,21);
view.query="样本5570";
assert.equal(context.reviewSlice(rows,view,groups).items[0],5570);
assert.equal(view.page,0);
view.query="";view.filter="涨停";
assert.equal(context.reviewSlice(rows,view,groups).total,0);

vm.runInContext(fs.readFileSync("tianshu/session.js","utf8"),context);
context.price=String;
context.clock=String;
const when=t=>"2026-09-30T10:00:"+t+"+08:00";
const first={signal_id:"test",version:1,phase:"连续竞价",name:"测试",formal:true,state:"有效",
  expires_at:when("30"),first_price:"10",first_at:when("03"),first_source_time:when("01"),
  invalid_below_cny:"9",reasons:["量价触发"]};
const quote={name:"样本",entity_id:"SZ:stock:000001",formal:true,source_time:when("05"),received_time:when("06"),
  kind:"trade",timely:true,price:"11",intraday_signals:[first]};
const tape={rows:[quote],time_proof:{valid:true},mode:"intraday",trade_date:"2026-09-30",checked_at:when("07")};
assert(context.decisionPanel(tape).includes("+10.00%"));
for(const patch of [{kind:"indicative"},{source_time:when("03")},{source_time:when("08")},{timely:false},
  {received_time:when("01")},{source_time:"2026-09-29T10:00:05+08:00"}])
  assert.equal(context.signalMovement(tape,{...quote,...patch},first),null);
for(const patch of [{mode:"historical"},{time_proof:{valid:false}},{awaitingRefresh:true},{checked_at:when("21")}])
  assert.equal(context.signalMovement({...tape,...patch},quote,first),null);
assert.equal(context.decisionLanes(tape).get("已确认").length,1);
quote.risk_stop=true;
assert.equal(context.decisionLanes(tape).get("风险暂停").length,1);
quote.intraday_signals.push({...first,version:2,state:"已撤回",formal:false});
assert.equal(context.decisionLanes(tape).get("已确认").length,0);
assert.equal(context.decisionLanes(tape).get("已撤回或更正").length,1);
assert.equal(quote.intraday_signals[0].first_price,"10");
console.log("Signal timeline and stale quote checks passed");

vm.runInContext(fs.readFileSync("tianshu/history-market.js","utf8"),context);
const item=(entity,day,end,difference)=>({entity,day,followup:[{bars:1,state:"日期已对齐",end,difference}]});
const cases=[item("a","01","02",2),item("b","01","02",4),item("a","02","03",50),item("a","03","04",-1)];
const quality=context.learningQuality(cases);
assert(quality.includes("由非负转负"));
assert(quality.includes("3.00 个百分点"));
assert(!quality.includes("50.00 个百分点"));
assert(context.learningQuality([...cases,cases[0]]).includes("重复证券"));
assert(context.learningQuality([item("a","01","02",null)]).includes("对齐 0 个起点日"));

context.document={addEventListener(){}};
context.stamp=String;
vm.runInContext(fs.readFileSync("tianshu/operations.js","utf8"),context);
const health={schedule:{state:"running",jobs:{session:{state:"observed",at:when("06")}},next_at:when("20")}};
const live={...tape,refresh:{eligible_at:{market:when("21")}},rows:[{...quote,source:"A"},{...quote,source:"A"},
  {...quote,source:"B",received_time:when("20")}],last_refresh:{circuits:{primary:{source:"B",state:"熔断",reason:"rate_limit",consecutive:3}}}};
const lines=()=>context.healthLines(null,live,health,Date.parse(when("07"))).join("\n");
assert(lines().includes("核时有效 1 只"));
assert(lines().includes("限流 连续 3 次"));
assert(lines().includes("B · 本批无可核有效实收"));
assert(lines().includes("全市场 "+when("21")));
health.closed_day=true;
assert(!lines().includes(when("21")));
