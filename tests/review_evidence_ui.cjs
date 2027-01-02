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
