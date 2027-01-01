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
