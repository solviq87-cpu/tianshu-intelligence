"use strict";

function signalChanges(signal){
  return (signal.changes||[]).map(step=>{
    const label=step.state==="有效"?"重新触发":esc(step.state);
    const observed=step.source_time?" · 源时 "+esc(clock(step.source_time)):"";
    const quote=step.price==null?"":" · "+price(step.price)+" 元";
    return esc(clock(step.known_at))+" "+label+observed+quote;
  }).join("<br>");
}
function marketWindow(m){
  if(!m)return "缺少独立完整名册，无法判断市场覆盖。";
  if(!m.valid)return esc(m.scope)+" 独立名册已过期。";
  const count=esc(m.scope)+" · 独立名册 "+m.total+" 只 · 本批缺 "+m.absent+" 只，范围外 "+m.outside+" 只。";
  if(m.covered_10m==null)return count+"仅在校时有效的当日连续竞价阶段核对十分钟覆盖。";
  const cycle=m.market_minutes>10?"设定 "+m.market_minutes+" 分钟，窗口内有效 "+m.received_window+" 只，"+
    (m.covered_window?"覆盖完整名册。":"未覆盖完整名册。"):"";
  return count+cycle+"近十分钟有效 "+m.received_10m+" 只，"+(m.covered_10m?"此窗口收齐，持续轮次待验。":"此窗口未覆盖完整范围。");
}
function screenTime(scan,checked){
  const time=at=>stamp(at).slice(11).replace(/(\.\d*?[1-9])0+$|\.0+$/,"$1");
  const at=time(scan), known=checked&&time(checked);
  return "筛选 "+esc(at)+(known&&known!==at?" · 本机核实 "+esc(known):"");
}
function screenLabel(item){
  const scope=esc(item.phase)+" · "+esc(item.name)+" · "+screenTime(item.captured_at,item.checked_at);
  const excluded=item.excluded_suspended?" · 停牌排除 "+item.excluded_suspended+" 只":"";
  return scope+excluded+(item.count==null?" · 待补，"+esc(item.gap):" · 当时筛出 "+item.count+" 只");
}
function screenPanel(data){
  if(!data.screens?.length)return "";
  const stocks=new Map(data.rows.map(row=>[row.entity_id,row]));
  return `<section class="panel data-panel"><div class="section-head"><h2>盘中筛选</h2><small>${data.screens.some(s=>s.count==null)?"部分扫描待核 · ":""}${data.rows.filter(r=>r.formal).length} 只信号有效</small></div>
    <p class="muted">按原件排序。量价同时触发、风险及有效期均通过后进入本机待审。同一信号的后续变化保留原判。</p>
    ${data.screens.map(s=>`<p><b>${screenLabel(s)}</b></p>
      ${s.order.map(key=>{
        const stock=stocks.get(key);
        const e=stock.screens.find(t=>t.name===s.name&&t.phase===s.phase&&t.version===s.version);
        return `<p class="check"><button type="button" class="text-link" data-screen-stock="${esc(key)}">
          ${e.rank}　${esc(stock.name)}　${esc(key.split(":").at(-1))} →</button>
          <br>首次${screenTime(e.first_at,e.first_checked_at)} · ${price(e.first_price)} 元　当前状态 ${esc(e.state)}</p>`;
      }).join("")}`).join("")}</section>`;
}
function sessionHold(row){
  return row.event_hold==="block"?"事件风险拦截":row.event_hold==="review"?"事件待核":"";
}
function sessionEvidence(row){
  const auction=row.auction, relay=row.relay;
  const fields=[];
  if(row.basic){
    const b=row.basic;
    const timing=b.vendor_time?"供应商报时 "+esc(clock(b.vendor_time))+"，逐股源时刻待核":
      b.trade_date?"原报日期 "+esc(b.trade_date)+"，缺逐股源时刻":"原表无逐股源端日期和时间";
    fields.push(["基础观察",esc(b.source)+" · "+esc(b.version)+" · 本机接收 "+esc(clock(b.received_time))],
      ["时点待核",timing+"，仅供核对，不用于即时判定或估值。"],
      ["原报成交量",esc(b.volume_lots)+" 手"]);
    if(b.pct_basis)fields.push(["观察涨跌幅",esc(b.pct_basis)]);
    for(const [key,label,unit] of [["amount_cny","原报成交额"," 元"],["speed_raw","涨速原值（单位待核）",""],
      ["turnover_pct","换手率","%"],["volume_ratio","量比",""],["total_cap_cny","总市值"," 元"],
      ["float_cap_cny","流通市值"," 元"]]){
      if(b[key]!=null)fields.push([label,esc(b[key])+unit]);
    }
  }
  if(row.event_hold)fields.push(["同代码日线事件",sessionHold(row)+"，请核对证券身份及事件记录"]);
  if(row.source)fields.push(["行情证据",esc(row.source)+" · 源 "+esc(clock(row.source_time))+" · 接收 "+esc(clock(row.received_time))]);
  const earlier=row.previous_quote;
  if(earlier)fields.push(["前批较新报价",price(earlier.price)+" 元 · "+esc(earlier.source)+" · 源 "+
    esc(clock(earlier.source_time))+" · 接收 "+esc(clock(earlier.received_time))+" · 仅供对照"]);
  if(row.price!=null)fields.push(["证据时效",row.timely?"核对时已校时且在 15 秒内":"仅供基础观察"]);
  if(row.sector_watch)fields.push(["板块重点","上一交易日强势板块前排，已核今日名册。仅用现有重点余量复核行情。"]);
  if(row.trend_watch)fields.push(["趋势观察","上一交易日进入"+esc(row.trend_watch.join("、"))+"，已核今日名册。只用重点余量复查，启动仍需当日量价确认。"]);
  if(row.level_watch){
    const watch=row.level_watch;
    for(const level of watch.levels){
      const name=level.kind==="momentum"?"盘中动量":"封板前哨";
      fields.push([name+" · 量价待核","原条件为 "+price(level.price_cny)+" 元及 "+esc(level.minimum_shares)+
        " 股，实报 "+price(row.price)+" 元、累计 "+esc(watch.volume_shares)+" 股。仅按现有配额补证，筛选和风险待核。"]);
    }
  }
  if(auction.indicative)fields.push(["竞价指示",price(auction.indicative.price)+" 元 · "+esc(clock(auction.indicative.source_time))+" · 仅供观察"]);
  if(auction.matched)fields.push(["开盘撮合",price(auction.matched.price)+" 元 · 相对前收 "+esc(auction.gap_pct)+"%"]);
  if(relay.touched){
    fields.push(["封板",relay.confirmed_close?"已确认收盘封板 · "+relay.streak+" 连板":
      relay.sealed?"盘中封板，待收盘确认":relay.breaks?"已开板":"仅证实触及涨停"]);
    if(relay.first_at){
      fields.push(["时间","首封 "+clock(relay.first_at)+" · 末封 "+clock(relay.last_at)+" · 打开 "+relay.breaks+" 次"],
        ["盘面",relay.seal_shares+" 股封单 · 成交 "+yuan(relay.amount_cny)+" · 板块最高 "+relay.sector_streak+" 板"]);
    }
  }
  for(const e of row.screens||[]){
    fields.push([esc(e.name),esc(e.phase)+" · 首次"+screenTime(e.first_at,e.first_checked_at)+" · "+price(e.first_price)+" 元 · 原第 "+e.first_rank+" 名"],
      ["原依据",esc(e.first_reasons.join(" · "))],["最近筛选",esc(clock(e.latest_at))],["当前状态",esc(e.state)]);
    const proof=e.confirmation;
    if(proof){
      if(proof.price_cny)fields.push(["原触发条件","价格至少 "+price(proof.price_cny)+" 元，累计成交至少 "+
        proof.minimum_shares+" 股。实报 "+proof.volume_shares+" 股，低于 "+price(proof.invalid_below_cny)+" 元失效。"]);
      const coverage={clear:"已核",block:"拦截",unknown:"待核"};
      if(proof.coverage){
        fields.push(["风险核对",["市场","板块","公告"].map((name,i)=>name+" "+
          (coverage[proof.coverage[["market","sector","announcement"][i]]]||"待核")).join(" · ")+
          " · 个股风险分 "+esc(proof.risk_score??"缺失")]);
      }
      fields.push(["实报成交",yuan(proof.amount_cny)+" · 换手 "+(proof.turnover_pct==null?"缺失":esc(proof.turnover_pct)+"%")],
        ["量价与风险",esc(proof.reasons.join(" · "))]);
    }
    if(e.rank!=null&&e.latest_at!==e.first_at)fields.push(["最新依据","第 "+e.rank+" 名 · "+esc(e.reasons.join(" · "))]);
  }
  for(const s of row.intraday_signals||[]){
    fields.push(["盘中信号 "+esc(s.signal_id.slice(0,10)),esc(s.phase)+" · 第 "+s.version+" 版 · "+esc(s.state)],
      ["首次判断",esc(stamp(s.first_at))+" · "+price(s.first_price)+" 元 · 规则 "+esc(s.rule_version)],
      ["原判条件",esc(s.first_reasons?.join(" · ")||"原始分项待核")],
      ["变化依据",esc(s.reasons.join(" · "))+" · 低于 "+price(s.invalid_below_cny)+" 元失效"]);
    if(s.changes?.length)fields.push(["盘中变化",signalChanges(s)]);
    if(s.formal)fields.push(["本机待审","有效至 "+esc(stamp(s.expires_at))+" · 不会自动发送"]);
  }
  for(const e of row.prefilters||[])fields.push([esc(e.name),esc(e.phase)+" · "+esc(e.reasons.join(" · "))]);
  const kinds={move:"异动",focus_in:"加入重点",focus_out:"退出重点"};
  for(const e of row.events)fields.push([kinds[e.kind],esc(e.reason)+" · "+esc(e.source)+" · "+esc(clock(e.source_time))+
    (e.focus_state?" · "+esc(e.focus_state):e.active?"":" · 已过期")]);
  if(row.intervals_ms?.length)fields.push(["重点实收间隔",row.intervals_ms.slice(-5).map(n=>(n/1000)+" 秒").join(" / ")]);
  if(row.risk_stop)fields.push(["硬风险已知",esc(stamp(row.risk_stop.known_at))+" · 未取得更新的解除依据"]);
  if(row.reasons.length)fields.push(["需注意",esc(row.reasons.join(" · "))]);
  return fields.map(([k,v])=>`<dt>${k}</dt><dd>${v}</dd>`).join("");
}
function sessionMode(data){
  return data.mode==="intraday"?"本机观测":data.mode==="historical"?"历史回放":"合成样例";
}
function sameSession(batch,data){
  return batch?.session_scope&&batch.session_scope===data.session_scope;
}
function sessionDaily(data){
  const linked=new Map();
  const batch=runs.find(r=>sameSession(r,data));
  if(!batch)return linked;
  const prior=v=>String(v).replace(/(\.\d*?)0+$/,"$1").replace(/\.$/,"");
  const tape=new Map(data.rows.map(r=>[r.entity_id,r]));
  for(const row of batch.rows){
    const item=tape.get(row.entity_id);
    if(item&&row.name===item.name&&row.sector===item.sector&&prior(row.prior)===prior(item.prior)){
      linked.set(row.entity_id,{batch,row});
    }
  }
  return linked;
}
function wireSessionDaily(area,daily){
  for(const b of area.querySelectorAll("[data-session-daily]")){
    const link=daily.get(b.dataset.sessionDaily);
    if(link)b.onclick=()=>openStock(link.batch,link.row);
  }
}
function sessionRows(rows,open,daily,lazy=false){
  return rows.map(r=>`<details data-entity="${esc(r.entity_id)}" ${open.has(r.entity_id)?"open":""}>
      <summary class="session-row"><span><b>${esc(r.name)}</b><small>${esc(code(r))}</small></span>
      <span>${r.basic?`基础观察 ${price(r.basic.value)} · ${esc(r.basic.pct)}%`:r.price===null?"—":price(r.price)}${r.pct==null?"":` <b class="${changeClass(r)}">${esc(r.pct)}%</b>`}
        <small>前收 ${price(r.prior)}${r.basic?" · 源时刻缺失":r.price===null?"":r.kind==="indicative"?" · 指示价":r.timely?" · 已核时":" · 仅观察"}</small></span>
      <span>${r.event_hold?sessionHold(r)+" · ":""}${r.focus?"重点 · ":r.personal_watch?"本人自选 · ":r.trend_watch?"趋势观察 · ":r.sector_watch?"板块重点 · ":r.priority?"优先刷新 · ":r.level_watch?"量价待核 · ":""}${r.risk_stop?"风险拦截":r.formal?"信号有效":r.basic?"仅供核对":esc(r.status)}<small>${r.age_ms==null?"无源时间":"核对时距源 "+(r.age_ms/1000)+" 秒"}</small></span>
      ${icon("down")}</summary><dl>${!lazy||open.has(r.entity_id)?sessionEvidence(r):""}</dl>
      ${daily.has(r.entity_id)?`<button class="text-link" data-session-daily="${esc(r.entity_id)}">查看同批日线判定 →</button>`:""}</details>`).join("");
}
// A delayed reply cannot extend a signal. The display can remove an
// approval, never grant one. The next server read remains authoritative.
function sessionRequestClock(){
  const wall=Date.now(), start=performance.now();
  return ()=>Math.max(performance.now()-start,Date.now()-wall);
}
function watchSessionExpiry(data,elapsed,repaint,area){
  if(!elapsed||data?.mode!=="intraday")return;
  const checked=Date.parse(data.checked_at);
  const pending=[];
  function deadline(end){
    const left=Date.parse(end)-checked;
    return Number.isFinite(left)?Math.max(0,left-1):0;
  }
  if(data.morning?.overseas)pending.push({overseas:true,due:deadline(data.morning.overseas.display_until)});
  if(data.distribution_hint)pending.push({distribution:true,due:deadline(data.distribution_hint.display_until)});
  for(const row of data.rows){
    if(row.basic)pending.push({row,due:deadline(row.basic.display_until)});
    if(row.level_watch)pending.push({row,watch:true,due:deadline(row.level_watch.expires_at)});
    for(const signal of row.intraday_signals||[]){
      if(!signal.formal)continue;
      pending.push({row,signal,due:deadline(signal.expires_at)});
    }
  }
  pending.sort((a,b)=>b.due-a.due);
  function check(later){
    const age=elapsed();
    const expiredWatch=new Set();
    let changed=false;
    while(pending.length&&pending.at(-1).due<=age){
      const {row,signal,distribution,watch,overseas}=pending.pop();
      if(!signal){
        if(overseas)delete data.morning.overseas;
        else if(distribution)delete data.distribution_hint;
        else if(watch){
          delete row.level_watch;
          if(!row.focus&&!row.priority)expiredWatch.add(row.entity_id);
        }
        else{
          delete row.basic;
          data.coverage.untimed=Math.max(0,data.coverage.untimed-1);
        }
        changed=true;
        continue;
      }
      data.awaitingRefresh=true;
      const state="已到复核时限";
      signal.formal=false;
      signal.state=state;
      for(const entry of row.screens||[]){
        if(entry.signal_id===signal.signal_id){entry.formal=false;entry.state=state;}
      }
      row.formal=row.intraday_signals.some(s=>s.formal);
      changed=true;
    }
    if(expiredWatch.size){
      for(const batch of data.refresh.batches){
        if(batch.lane==="focus")batch.entities=batch.entities.filter(e=>!expiredWatch.has(e));
      }
      data.refresh.batches=data.refresh.batches.filter(b=>b.entities.length);
    }
    if(changed){
      data.formal=data.rows.some(r=>r.formal);
      if(later)repaint();
    }
    if(pending.length){
      const timer=setTimeout(()=>check(true),Math.max(1,pending.at(-1).due-age));
      if(area)area.sessionExpiry=timer;
    }
  }
  check(false);
}
function distributionHint(d){
  if(!d)return "";
  return '<p><strong>涨跌分布 · 低频观察</strong>　上涨 '+esc(d.up)+' · 下跌 '+esc(d.down)+
    ' · 平盘 '+esc(d.flat)+' · 停牌 '+esc(d.halted)+' · 涨停 '+esc(d.upper)+' · 跌停 '+esc(d.lower)+
    '</p><p class="muted">AShareAPI · '+(d.trade_date?esc(d.trade_date)+' 缺源时刻':'源日期和时刻未核')+
    ' · 本机接收 '+esc(clock(d.received_time))+'。含风险警示股，触及收盘限价不代表封板。仅供核对，不计入覆盖或风控。</p>';
}
function morningOverseas(info,expanded){
  const limit="港股竞价指示不作开盘价，A50 不代表创业板宽度。外围仅供对照，不计分、不触发交易。";
  if(!info)return '<p class="muted">美港股、A50、汇率和商品缺授权时点原件。'+limit+'</p>';
  const unit={point:"点","CNH/USD":"离岸人民币 / 美元","USD/troy_oz":"美元 / 金衡盎司"};
  const phase={close:"正式收盘",trade:"成交",spot:"即期报价"};
  const times=q=>"交易日 "+esc(q.market_date)+" · 源时 "+esc(q.source_time)+
    " · 北京时间到件 "+esc(stamp(q.received_time))+" · 首知 "+esc(stamp(q.known_at));
  return `<p><strong>外围观察 · 盘前原件</strong></p>
    ${info.rows.map(r=>`<p>${esc(r.name)} ${esc(r.contract||"")} · ${esc(phase[r.phase])}
      ${esc(r.value.value)} ${esc(unit[r.unit])} · 相对同口径基准 ${esc(r.reference.value)} 变化 ${esc(r.change_pct)}%</p>`).join("")}
    ${info.missing.length?"<p>缺证 · "+info.missing.map(esc).join("、")+"</p>":""}
    <details data-overseas${expanded?" open":""}><summary>核对来源、时区与基准时点</summary>
      ${info.rows.map(r=>`<p>${esc(r.entity_id)} · ${esc(r.timezone)} · 来源 ${esc(r.source)} · 上游 ${esc(r.upstream)}
        <br>现值 · ${times(r.value)}<br>基准 · ${times(r.reference)}</p>`).join("")}</details>
    <small>${limit}</small>`;
}
function morningPanel(data,expanded=false){
  const p=data?.morning;
  if(!p)return "";
  const rows=data.mode==="intraday"&&data.trade_date===p.day?data.rows:[];
  const stocks=new Map(rows.map(r=>[r.entity_id,r])), m=data.coverage?.market;
  const timed=r=>data.time_proof?.valid&&!data.awaitingRefresh&&(r.quote_timely||r.timely)&&r.kind==="trade"&&r.pct!=null;
  const complete=m?.valid&&!m.absent&&!m.outside&&rows.length&&rows.length===m.total&&rows.every(timed);
  const count=sign=>rows.filter(r=>Math.sign(Number(r.pct))===sign).length;
  const breadth=complete?esc(m.scope)+" · 涨 "+count(1)+" / 平 "+count(0)+" / 跌 "+count(-1):"缺完整同钟名册与成交，宽度待核";
  const pct=n=>n==null?"待核":esc(n)+"%";
  const risk=h=>h==="block"?"风险拦截":h?"风险待核":"未见事件拦截";
  const actions={publish:"发布",correct:"更正",withdraw:"撤回",resolve:"解除"};
  function check(item){
    const r=stocks.get(item.entity_id);
    if(!r)return "尚无当日对应观测";
    if(!item.aligned)return "名称、板块或前收不符，停止关联";
    const a=r.auction, match=a.matched;
    const quote=match?"实际撮合 "+price(match.price)+" 元 · "+esc(clock(match.source_time)):
      a.indicative?"仅有指示价，未核实撮合":"缺实际撮合";
    const stop=item.risk||item.hold||item.current_hold||r.risk_stop||r.event_hold||
      ["暂停","冲突","风险拦截"].includes(r.status);
    const trade=timed(r)?"成交 "+price(r.price)+" 元 · "+pct(r.pct)+" · "+esc(clock(r.source_time)):"成交时点待核";
    const volume=timed(r)&&r.level_watch?"累计 "+esc(r.level_watch.volume_shares)+" 股":"累计量待核";
    const signals=(r.intraday_signals||[]).map(s=>esc(s.name)+" · "+esc(s.state)).join("，");
    return quote+"<br>"+trade+" · "+volume+" · "+esc(r.status)+
      (stop?" · <strong>风险或冲突，停止确认</strong>":"")+"<br>原量价信号："+(signals||"未确认");
  }
  return `<section class="panel data-panel"><h2>盘前预案 · 仅研究</h2>
    <p>${esc(p.day)} 北京时间 09:10 截止 · 本机核至 ${esc(clock(p.checked_at))}</p>
    <p>${esc(p.previous)} 冻结环境 ${esc(p.regime||"待核")} · ${esc(p.market.trend_name||"指数")} ${pct(p.market.trend_pct)}
      · 上涨占比 ${pct(p.market.up_pct)} · 等权涨跌 ${pct(p.market.profit_pct)}</p>
    <p>观察原主线能否延续。09:25 核对实际撮合，09:30 后结合市场宽度与原量价信号复核。缺证待核，风险拦截、冲突或信号撤回时停止确认。</p>
    <p>当日宽度 · ${breadth}</p>
    ${p.sectors.map(s=>`<p>${esc(s.name)} · ${s.mainline_conflict?"主线冲突":s.leadership==="active"?"强势":s.leadership==="fading"?"退潮":"待核"}
      · 披露净流 ${s.net_cny==null?"待核":esc(moneyShort(s.net_cny))} · ${esc(s.leadership_basis||"依据待核")}</p>`).join("")||"<p>主线与资金待核</p>"}
    <p>上次收盘后已知的官方重大事件及修订 · ${p.events.length} 条</p>
    ${p.events.map(e=>`<p>${esc(e.entity_id)} · ${esc(e.category)} · ${esc(actions[e.action])} · ${esc(e.title)} · ${risk(e.hold)}
      <br>发布 ${esc(stamp(e.published_at))} · 首知 ${esc(stamp(e.known_at))} · 入库 ${esc(stamp(e.imported_at))}</p>`).join("")}
    <small>仅含已关联原件，未收录的政策或公告仍待核。</small>
    ${morningOverseas(p.overseas,expanded)}
    ${p.watch.map(w=>`<div class="check"><strong>${esc(w.name)} · ${esc(w.entity_id)} · ${w.candidate?"原次日复核":"仅观察"}</strong>
      <p>${esc(w.plan)}${w.risk?" · 原风险待核":""} · 盘前 ${risk(w.hold)} · 当前 ${risk(w.current_hold)}</p>
      <p>${check(w)}</p></div>`).join("")||"<p>没有可核对的次日跟踪名单。</p>"}</section>`;
}
function signalMovement(data,row,s){
  const first=Number(s.first_price), last=Number(row.price);
  const origin=Date.parse(s.first_source_time), decision=Date.parse(s.first_at);
  const source=Date.parse(row.source_time), received=Date.parse(row.received_time), checked=Date.parse(data.checked_at);
  const sameDay=ms=>Number.isFinite(ms)&&new Date(ms+28800000).toISOString().slice(0,10)===data.trade_date;
  if(data.mode!=="intraday"||!data.time_proof?.valid||data.awaitingRefresh||row.kind!=="trade"||
    !row.timely||row.basic||!Number.isFinite(last/first)||!(first>0&&last>0)||
    ![origin,decision,source,received,checked].every(sameDay)||
    !(origin<=decision&&decision<source&&source<=received&&received<=checked&&checked-source<=15000))return null;
  return (last/first-1)*100;
}
function decisionLanes(data){
  const lanes=new Map(["风险暂停","已撤回或更正","已失效","待确认","已确认"].map(k=>[k,[]]));
  for(const row of data.rows){
    const latest=new Map();
    for(const s of row.intraday_signals||[]){
      const old=latest.get(s.signal_id);
      if(!old||s.version>old.version)latest.set(s.signal_id,s);
    }
    for(const s of latest.values()){
      const stop=row.risk_stop||row.event_hold||["暂停","冲突","风险拦截"].includes(row.status);
      const lane=/撤回|更正/.test(s.state)?"已撤回或更正":/过期|失效|已到复核时限/.test(s.state)?"已失效":
        stop?"风险暂停":s.formal&&s.state==="有效"&&row.formal&&data.mode==="intraday"&&
        data.time_proof?.valid&&row.timely&&!data.awaitingRefresh&&Date.parse(s.expires_at)>Date.parse(data.checked_at)?"已确认":"待确认";
      lanes.get(lane).push({row,s});
    }
  }
  return lanes;
}
function decisionPanel(data){
  if(!data?.rows)return '<p>盘前预案需有 09:10 截止证据，09:25 核实际撮合，开盘后核成交与风险。缺少当批原判，不能核对信号变化。</p>';
  const lanes=decisionLanes(data);
  if(![...lanes.values()].some(a=>a.length))return "<p>本批无逐笔信号留档，筛选线索和重点跟踪单列。</p>";
  return '<h3>信号跟踪 · 先查风险</h3><small>同一信号只列最新版。发现后变化以同日后续有效成交报价对比原判价，非成交收益。点击证券查看原判与历次变化。</small>'+
    [...lanes].map(([name,items])=>`<details class="check" ${items.length&&name!=="已确认"&&name!=="待确认"?"open":""}>
      <summary>${name} · ${items.length} 条</summary>${items.slice(0,30).map(({row,s})=>{
        const move=signalMovement(data,row,s);
        return `<p><button class="text-link" data-screen-stock="${esc(row.entity_id)}">${esc(row.name)} · ${esc(row.entity_id.split(":").at(-1))} →</button>
          ${esc(s.phase)} · ${esc(s.name)} · 第 ${s.version} 版 · 原记录 ${esc(s.state)}<br>
          发现 ${esc(clock(s.first_at))} · ${price(s.first_price)} 元 · ${move==null?"缺同日后续有效成交":esc(clock(row.source_time))+" 报 "+price(row.price)+" 元 · "+(move>0?"+":"")+move.toFixed(2)+"%"}
          <br>低于 ${price(s.invalid_below_cny)} 元失效 · ${esc(s.reasons.join("、"))}
          ${row.risk_stop?" · 硬风险未解除":""}${row.event_hold?" · "+sessionHold(row):""}</p>`;
      }).join("")}${items.length>30?"本组先列 30 条，完整记录见下方逐股依据。":""}</details>`).join("");
}
function discovery(data){
  const groups=[
    ["竞价",r=>r.auction?.matched||r.kind==="indicative"],["异动",r=>r.events.some(e=>e.kind==="move"&&e.active)],
    ["封板前哨",r=>r.screens?.some(s=>s.name.includes("封板"))],
    ["重点跟踪",r=>r.focus||r.priority],["趋势机会",r=>r.trend_watch],["风险拦截",r=>r.risk_stop||r.event_hold],
    ["失效跟踪",r=>r.intraday_signals?.some(s=>s.state!=="有效"||s.changes?.some(c=>c.state!=="有效"))]
  ];
  return `<section class="panel data-panel"><h2>盘中发现 · 观测与信号分列</h2>
    <div id="session-clock"></div><div class="brief">${groups.map(([label,test])=>{
      const rows=data?.rows?.filter(test)||[];
      return `<div><b>${label}</b><br>${rows.length?rows.slice(0,5).map(r=>
        `<button class="text-link" data-screen-stock="${esc(r.entity_id)}">${esc(r.name)} →</button>`).join(" "):data?.rows?"本批无可展示记录":"待取得时序证据"}</div>`;
    }).join("")}</div><small>仅列本批前五条线索。风险、有效期与正式状态以逐股依据为准。</small>${decisionPanel(data)}</section>`;
}
function renderSession(area,data,elapsed){
  // A long evidence grant must not retain every previous full-market response.
  if(elapsed&&area.sessionExpiry!=null){
    clearTimeout(area.sessionExpiry);
    delete area.sessionExpiry;
  }
  if(!data||data.unavailable){
    $("caption").textContent=data?.unavailable||"尚无盘中留档。等待获授权的盘中观测。";
    $("mode").textContent="";
    area.innerHTML=discovery(null)+morningPanel(data);
    deskClock(area.querySelector("#session-clock"),data);
    if(data?.morning)return 5000;
    return;
  }
  let marker;
  watchSessionExpiry(data,elapsed,()=>{
    if(marker&&marker.parentNode===area){
      renderSession(area,data);
      marker=area.firstElementChild;
    }
  },area);
  const c=data.coverage, plan=data.refresh, live=data.mode==="intraday";
  $("mode").textContent=sessionMode(data);
  $("caption").textContent=data.phase+" · 批次 "+stamp(data.as_of)+" · "+(live?"核对于 ":"按原时点核对 ")+clock(data.checked_at)+(data.formal?" · 有效信号已入本机待审":data.awaitingRefresh?" · 已到复核时限，等待新结果":" · 暂无有效信号");
  const lanes={event:"事件优先",focus:"重点轮转",market:"基础覆盖"};
  const delays=c.delays_ms;
  const daily=sessionDaily(data);
  const watch=data.rows.filter(r=>r.level_watch);
  const expanded=area.dataset.scopeRef===data.session_scope&&area.querySelector("details[data-overseas][open]");
  const open=new Set(area.dataset.scopeRef===data.session_scope?
    [...area.querySelectorAll("details[open]")].map(e=>e.dataset.entity):[]);
  area.dataset.scopeRef=data.session_scope;
  const ticker=id=>esc(id.replace(":stock:"," "));
  const statistics=[["本批可见价格",c.available+" / "+c.total],["报价距核对时点 ≤ 15 秒",c.fresh],
    ["重点证券",c.focus],["最慢接收",delays.length?delays.at(-1)+" 毫秒":"无有效回包"]];
  const exceptions=[["缺失",c.missing],["过期",c.stale],["阶段不符",c.phase_mismatch],["冲突",c.conflict],
    ["暂停",c.paused],["无有效载荷的回包",c.failed]].filter(([,n])=>n).map(([k,n])=>k+" "+n);
  const why={timeout:"超时",rate_limit:"限流",zero_fields:"字段为空",conflict:"冲突",archive:"竞价资料已归档，不计作报价"};
  area.innerHTML=discovery(data)+`<div class="panel figures">${statistics.map(([k,v])=>`<div><small>${k}</small><strong>${v}</strong></div>`).join("")}</div>
    <div class="panel data-panel"><h2>时点与覆盖</h2>
      <p>${esc(data.time_proof.state)}${data.time_proof.measured_at?" · 测于 "+esc(clock(data.time_proof.measured_at))+"，偏差 "+data.time_proof.offsets_ms.at(-1)+" 毫秒":""}。${data.time_proof.valid?"核对时满足报价时效 "+c.timely+" 只。":"即时资格暂停。"}</p>
      <p class="muted">${marketWindow(c.market)}</p>
      ${c.untimed?`<p>另有 ${c.untimed} 只基础观察缺少源时刻，未计入有效报价或即时信号。</p>`:""}
      ${distributionHint(data.distribution_hint)}</div>
    ${morningPanel(data,expanded)}
    ${screenPanel(data)}
    <div class="panel data-panel" data-session-rows><div class="section-head"><h2>竞价、封板与异动</h2>
    <small>${exceptions.join(" · ")||"仅统计本次名册"}</small></div>
    ${watch.length?`<p>量价待核 · 仅供观察　${watch.map(r=>`<button type="button" class="text-link" data-screen-stock="${esc(r.entity_id)}">${esc(r.name)} · ${esc(code(r))} →</button>`).join(" ")}</p>`:""}
    ${sessionRows(data.rows,open,daily,true)}</div>
    <div class="panel data-panel"><div class="section-head"><h2>刷新安排</h2><small>按本批预算核算，页面本身不采集行情</small></div>
    ${plan.market_at?`<p>基础轮转按北京时间 ${plan.market_at.map(esc).join("、")} 安排。</p>`:""}
    ${plan.focus_seconds?`<p>常规重点间隔 ${esc(plan.focus_seconds)} 秒${plan.priority_seconds?"，优先补核间隔 "+esc(plan.priority_seconds)+" 秒":""}。间隔受来源额度和退避限制，行情时效以逐股源时间为准。</p>`:""}
    ${plan.batches.map(s=>`<p class="check">${lanes[s.lane]}　${s.entities.map(ticker).join("、")}</p>`).join("")||'<p class="muted">当前没有可执行的刷新批次</p>'}
    ${plan.waiting.length?'<p>在途或等待　'+plan.waiting.map(ticker).join("、")+'</p>':""}
    ${plan.cancelled.length?'<p>已超时　'+plan.cancelled.map(ticker).join("、")+'</p>':""}
    ${plan.backoff.map(e=>`<p>${ticker(e.entity_id)} · ${why[e.reason]}，暂停重试</p>`).join("")}</div>`;
  deskClock(area.querySelector("#session-clock"),data);
  // Do not rebuild thousands of hidden evidence panels on every quote.
  // An opened row always uses the same local response as its summary.
  const tape=new Map(data.rows.map(r=>[r.entity_id,r]));
  area.querySelector("[data-session-rows]").addEventListener("toggle",event=>{
    const item=event.target, row=tape.get(item.dataset.entity);
    if(!row||!item.open)return;
    const details=item.querySelector("dl");
    if(details&&!details.hasChildNodes())details.innerHTML=sessionEvidence(row);
  },true);
  wireSessionDaily(area,daily);
  for(const button of area.querySelectorAll("[data-screen-stock]")){
    button.onclick=()=>{
      const item=area.querySelector('details[data-entity="'+CSS.escape(button.dataset.screenStock)+'"]');
      if(item){
        item.open=true;
        item.querySelector("summary").focus();
        item.scrollIntoView({block:"center"});
      }
    };
  }
  const latest=data.last_refresh;
  if(latest){
    const summary=document.createElement("section");
    summary.className="panel data-panel last-refresh";
    const route={primary:"主要来源",fallback:"独立补缺"};
    const title=latest.active?"最近一次主动采集":"最近一次本机到件";
    summary.innerHTML='<div class="section-head"><h2>'+title+'</h2><small>'+esc(stamp(latest.checked_at))+'</small></div>'+
      '<p>已留存 '+latest.accepted+' 条'+(latest.basic_received?' · 另收基础观察 '+latest.basic_received+' 条':'')+' · 取消 '+latest.cancelled+' · 忽略 '+latest.discarded+' · 拒收 '+latest.rejected+'</p>'+
      Object.entries(latest.circuits).map(([k,c])=>'<p class="check">'+route[k]+' · '+esc(c.source)+'　'+esc(c.state)+
        (c.reason?' · '+why[c.reason]+' · 连续 '+c.consecutive+' 次':'')+'</p>').join("")+
      latest.batches.map(s=>'<p class="check">'+lanes[s.lane]+' · '+route[s.route]+(s.probe?' · 小批试探':'')+
        ' · '+(why[s.status]||'已核对')+(s.received_time?' · 接收 '+esc(clock(s.received_time)):' · 未核到实收时刻')+
        ' · '+(s.basic_received!=null?'基础观察 '+s.basic_received:s.accepted)+' 条<br><small>'+
        s.entities.map(ticker).join("、")+'</small></p>').join("")+
      (latest.waiting.length?'<p>等待中的证券　'+latest.waiting.map(ticker).join("、")+'</p>':'');
    area.append(summary);
  }
  // Refresh only the active local projection. Freshness is computed by the server.
  marker=area.firstElementChild;
  if(live)return 5000;
}
