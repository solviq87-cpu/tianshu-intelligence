"use strict";
const test=require("node:test"),assert=require("node:assert/strict");
const vm=require("node:vm"),fs=require("node:fs");
const app=fs.readFileSync("tianshu/app.js","utf8");
const ctx=vm.createContext({document:{getElementById:()=>({})},moneyShort:String});
vm.runInContext(app.slice(0,app.indexOf("const price ="))+"const price=String;"+
  fs.readFileSync("tianshu/session.js","utf8"),ctx);
const day="2026-10-08", at=t=>day+"T"+t+"+08:00";
const stock={entity_id:"SZ:stock:009999",name:"甲",candidate:true,aligned:true,plan:"复核"};
const morning={day,previous:"2026-09-30",checked_at:at("09:10:00"),market:{},sectors:[],
  events:[{...stock,title:"<img>",category:"公告",action:"correct",published_at:at("08:00:00"),
    known_at:at("08:01:00"),imported_at:at("08:03:00")}],watch:[stock]};
test("pre-open workbench without a tape refreshes and escapes revisions",()=>{
  const area={};
  assert.equal(ctx.renderSession(area,{unavailable:"暂无",morning}),5000);
  assert.match(area.innerHTML,/更正 · &lt;img&gt;.*\s+<br>发布 .*08:00:00.*首知 .*08:01:00.*入库 .*08:03:00/);
  assert.doesNotMatch(area.innerHTML,/<img>|实际撮合 [0-9]/);
  ctx.renderSession(area,null);
  assert.equal(area.innerHTML,"");
});
test("indication, match, narrow denominator, withdrawal and conflicting identity",()=>{
  const row={...stock,auction:{indicative:{price:199}},status:"观察"};
  const data={morning,mode:"intraday",trade_date:day,rows:[row],time_proof:{valid:true},
    coverage:{market:{scope:"测试范围",valid:true,total:2,absent:1,outside:0}}};
  const view=()=>ctx.morningPanel(data);
  assert.match(view(),/仅有指示价/);
  row.auction.matched={price:99,source_time:at("09:25:00")};
  Object.assign(row,{timely:true,kind:"trade",pct:"1",price:101,source_time:at("09:30:02"),
    level_watch:{volume_shares:3000},intraday_signals:[{name:"合成规则",state:"已撤回"}]});
  assert.match(view(),/实际撮合 99 元 · 09:25:00.*成交 101.*累计 3000 股.*已撤回/);
  assert.match(view(),/宽度待核/);
  data.coverage.market={...data.coverage.market,total:1,absent:0};
  assert.match(view(),/涨 1 \/ 平 0 \/ 跌 0/);
  row.event_hold="block";
  assert.match(view(),/停止确认/);
  data.morning={...morning,watch:[{...stock,aligned:false}]};
  assert.match(view(),/停止关联/);
  assert.doesNotMatch(view(),/实际撮合 99/);
  data.trade_date="2026-10-09";
  assert.match(view(),/尚无当日对应观测/);
});
