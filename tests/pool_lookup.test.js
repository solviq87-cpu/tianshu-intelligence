"use strict";
// Run with node --test tests/pool_lookup.test.js. No browser or clipboard access.
const test=require("node:test"), assert=require("node:assert/strict");
const vm=require("node:vm"), fs=require("node:fs");
const script=fs.readFileSync("tianshu/pools.js","utf8");
const app=fs.readFileSync("tianshu/app.js","utf8");
function setup(){
  class Element {
    children=[];
    isConnected=true;
    replaceChildren(...items){this.children.forEach(x=>x.isConnected=false);this.children=items;}
    append(...items){this.children.push(...items);}
    setAttribute(){}
    querySelectorAll(){return [];}
    focus(){}
    select(){this.selected=true;}
  }
  const nodes={}, get=id=>nodes[id]??=new Element();
  const rows=["SH:stock:600001","SZ:stock:000002","SZ:stock:000003"].map((entity_id,i)=>({
    entity_id,signal_id:"s"+i,snapshot_id:"p"+i,name:"私有名称"+i,sector:"行业",price:10,pct:1,
    status:i===2?"blocked":"eligible",reasons:["原判"]}));
  const [a,b,c]=rows.map(r=>({...r,active:true,formal:false,reasons:["<原依据>"]}));
  const pools=Array.from({length:22},(_,i)=>({name:"池"+i,state:"ready",members:[],reason:"同批"}));
  Object.assign(pools[1],{members:[a,a,b,c],session_focus:[b]});
  Object.assign(pools[2],{members:[a]});
  Object.assign(pools[3],{state:"partial",members:[a]});
  pools[4].state="missing";
  pools[5].state="not_run";
  pools[6].members=[{...a,active:false}];
  pools[7].inactive=[a];
  const run={mode:"daily",as_of:"2027-01-04T15:10:00+08:00",expired:false,trade_date:"2027-01-04",batch_ref:"batch",rows};
  const data={pools,as_of:run.as_of,rows:rows.map(r=>({...r,patterns:[],scan:{hit:null,reasons:[]}}))};
  const accessState={state:"paired",expires_at:new Date(Date.now()+60000).toISOString(),heads:{close:"batch",event:null}};
  const writes=[];
  const ctx=vm.createContext({run,accessState,document:{getElementById:get,createElement:()=>new Element()},
    nextRead:Date.now()+60000,section:"pools",exiting:false,Option:Element,readable:String,
    localSearch:(r,q)=>r.entity_id.includes(q),changeClass:()=>"flat",code:r=>r.entity_id,
    navigator:{clipboard:{writeText:async text=>writes.push(text)}},
    apiFetch:async url=>{assert.equal(url,"/api/access");return {ok:true,json:async()=>accessState};}});
  vm.runInContext(app.slice(0,app.indexOf("const price ="))+"const price=String;\n"+script,ctx);
  const render=()=>ctx.renderPools(get("area"),data);
  render();
  return {ctx,run,pools,render,writes,get,controls:()=>get("pool-copy").children,
    search:value=>get("filter-pool").oninput({target:{value}})};
}
test("page groups real memberships once, escapes reasons and separates gaps",()=>{
  const {get,search}=setup();
  const html=get("pool-facts").innerHTML;
  for(const token of ["有效记录 2 池","部分可判","待补证据","未运行","研究记录","已失效","&lt;原依据&gt;"])
    assert.ok(html.includes(token),token);
  assert.ok(!html.includes("<原依据>"));
  search("000003");
  assert.match(get("pool-facts").innerHTML,/风险拦截/);
  assert.match(get("pool-facts").innerHTML,/无法确认完整命中数/);
});
test("click copies only visible identifiers and never personal records",async()=>{
  const {controls,writes,search,get}=setup();
  assert.deepEqual(writes,[]);
  assert.match(controls()[1].textContent,/2027-01-04 · 池1/);
  await controls()[0].onclick();
  assert.deepEqual(writes,["600001\n000002"]);
  search("000002");
  await controls()[0].onclick();
  assert.equal(writes[1],"000002");
  search("000003");
  assert.ok(controls()[0].disabled);
  search("unmatched");
  assert.ok(controls()[0].disabled);
  assert.match(get("pool-facts").innerHTML,/无符合/);
});
test("unverified, stale, inactive, malformed and private lists fail closed",async()=>{
  for(const state of ["partial","missing","not_run"]){
    const t=setup(); t.pools[1].state=state;t.render();assert.ok(t.controls()[0].disabled);
  }
  const t=setup();
  for(const change of [{status:"observe"},{event_hold:"block"},{risk_stop:true},{sector_warnings:["待核"]}]){
    const u=setup();Object.assign(u.run.rows[0],change);u.search("600001");assert.ok(u.controls()[0].disabled);
  }
  t.pools[1].name="重点跟踪";t.render();assert.ok(t.controls()[0].disabled);
  t.pools[1].name="扫描";
  for(const patch of [{active:false},{valid_until:"2020-01-02T15:00:00+08:00"},{revoked_at:"2020-01-01T15:00:00Z"},{entity_id:"SH:stock:600001\n私密"},{status:"blocked"}]){
    t.pools[1].members=[{...t.pools[2].members[0],...patch}];t.render();assert.ok(t.controls()[0].disabled);
  }
  for(const state of ["locked","demo"]){
    t.ctx.accessState.state=state;t.render();assert.equal(t.controls().length,0);
    assert.ok(!t.get("pool-facts").innerHTML.includes("跨池核对"));
  }
  for(const change of [u=>u.run.expired=true,u=>u.pools[1].members[0].valid_until="2000-01-01",u=>u.ctx.nextRead=0,u=>u.ctx.accessState.expires_at="",
    u=>u.ctx.apiFetch=async()=>({ok:true,json:async()=>({...u.ctx.accessState,heads:{close:"other"}})})]){
    const u=setup();change(u);await u.controls()[0].onclick();assert.deepEqual(u.writes,[]);
  }
});
test("permission failure leaves selectable text, filter changes cancel pending reads",async()=>{
  for(const clipboard of [undefined,{writeText:async()=>{throw Error();}}]){
    const t=setup();t.ctx.navigator.clipboard=clipboard;await t.controls()[0].onclick();
    const [,msg,field]=t.controls();
    assert.ok(field.readOnly&&field.selected);assert.match(msg.textContent,/未自动复制/);
    assert.equal(field.value,"600001\n000002");
  }
  const t=setup(),pending=t.controls()[0].onclick();
  t.search("000002");await pending;assert.deepEqual(t.writes,[]);
});

test("one daily row keeps independent labels and later vetoes",()=>{
  const {ctx,run,pools}=setup();
  const row=run.rows[0];
  row.rules=[{name:"动量",hit:true},{name:"突破",hit:true},{name:"质量",hit:false}];
  pools[1].name="一进二";pools[2].name="二进三";
  const line=()=>{
    const rows=ctx.combinedDaily(run,{pools}).filter(i=>i.row===row);
    assert.equal(rows.length,1);
    return rows[0];
  };
  assert.equal(line().state,"正式日线入选");
  assert.equal(line().labels.filter(n=>n==="一进二").length,1);
  assert.ok(line().labels.includes("动量")&&line().labels.includes("突破"));
  assert.ok(!line().labels.includes("质量"));
  pools[2].members=[];
  assert.ok(!line().labels.includes("二进三"));
  row.risk_stop=true;
  assert.equal(line().state,"风险拦截");
  assert.ok(line().labels.includes("动量"));
  row.risk_stop=false;row.original_status="eligible";row.status="no_match";
  assert.equal(line().state,"撤回或失效");
  row.status="eligible";run.expired=true;
  assert.equal(line().state,"留档回看");
});
test("session clock attaches to the replacement node without any daily batch",()=>{
  let current,called=[];
  const area={dataset:{},querySelectorAll:()=>[],querySelector:q=>q==="#session-clock"?current:{addEventListener(){}},
    set innerHTML(s){assert.match(s,/id="session-clock"/);current={}}};
  const ctx=vm.createContext({runs:[],$:()=>({}),stamp:String,clock:String,esc:String,
    deskClock:node=>called.push(node)});
  vm.runInContext(fs.readFileSync("tianshu/session.js","utf8"),ctx);
  const data={mode:"intraday",session_scope:"only",coverage:{delays_ms:[]},rows:[],time_proof:{},
    refresh:{batches:[],cancelled:[],waiting:[],backoff:[]}};
  for(const value of [data,data,null,data]){
    const old=current;
    ctx.renderSession(area,value);
    assert.notEqual(current,old);
    assert.equal(called.at(-1),current);
  }
  assert.equal(called.length,4);
});
