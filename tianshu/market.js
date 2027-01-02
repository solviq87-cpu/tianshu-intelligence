"use strict";
// Rendering only. All figures and window membership come from the same frozen view.
let chartRequest, period="day";
function clearChart(){
  if(chartRequest)chartRequest.abort();
  chartRequest=null;
}
function moneyShort(s){
  if(s==null)return "缺失";
  const n=Number(s);
  if(!Number.isFinite(n))return String(s)+" 元";
  return Math.abs(n)>=1e8?(n/1e8).toFixed(2)+" 亿":Math.abs(n)>=1e4?(n/1e4).toFixed(2)+" 万":price(n)+" 元";
}
const balance=(up,flat,down,total)=>'<svg class="balance" viewBox="0 0 100 2" preserveAspectRatio="none" aria-hidden="true">'+
    (total?'<rect width="100" height="2" fill="#178978"/><rect width="'+((up+flat)*100/total)+'" height="2" fill="#c3cdd7"/><rect width="'+(up*100/total)+'" height="2" fill="#d54c54"/>':'')+'</svg>';
function regimeFacts(value){
  if(!value)return "";
  const inputs=Object.entries(value.observed||{}).map(([name,score])=>name+" "+score+" 分");
  const measured=inputs.length?'<p>已核分项 · '+esc(readable(inputs.join(" · ")))+'</p>':"";
  if(!value.regime){
    const note="攻防环境待核 · 缺少"+esc(value.missing.join("、"));
    return measured?'<details><summary>'+note+'</summary>'+measured+'</details>':'<p class="muted">'+note+'</p>';
  }
  const label={trend:"趋势",momentum:"动量",breakout:"突破",quality:"质量",reversal:"反转"};
  const weights=Object.entries(label).map(([k,n])=>n+" "+value.multipliers[k]+"%").join(" · ");
  return '<details><summary>原判环境 · '+esc(value.regime)+'　进攻 '+esc(value.attack)+' 分 · 防守 '+esc(value.defense)+
    ' 分</summary>'+measured+'<p>当日策略分数调整倍率</p><p>'+esc(weights)+'</p><small>按已核市场分项计算，硬风险单独拦截。</small></details>';
}
function renderMarket(batch){
  const v=batch.market_view, m=batch.breadth, c=batch.context;
  const data=v.sectors, view=$("market-view");
  const metric=(name,value,hint)=>'<div><small>'+esc(name)+'</small><strong>'+esc(value)+'</strong><small>'+esc(hint)+'</small></div>';
  const limits=(g)=>g.limit_count?g.sealed+" / "+g.opened+" · 已核 "+g.limit_count+" 家":"限价缺证";
  view.innerHTML='<div class="market-grid"><section class="panel breadth"><div class="section-head"><h2>'+
    (m?'全市场宽度':'本批涨跌分布')+'</h2><small>'+ (m?'合格 '+m.qualified_observed+' / '+m.universe_size+' 家':'仅本批 '+v.count+' 家 · 全市场分母未提供')+'</small></div>'+
    distribution(m,v,"distribute")+'<p class="muted">'+(m?'宽度 '+(m.score===null?'覆盖不足，未计分':esc(m.score)+' 分')+' · '+attribution(m):esc(origin(batch))+' · '+esc(stamp(batch.as_of)))+'</p>'+regimeFacts(batch.regime)+'</section>'+
    '<section class="panel figures">'+metric("本批等权涨跌",v.mean_pct+"%",v.count+" 只已核价")+
    metric("本批成交额",moneyShort(v.amount),"覆盖 "+v.amount_count+" / "+v.count+" 只")+
    metric("风险拦截",v.blocked+" 只","观察 "+v.observed+" 只")+
    metric("收盘涨停 / 触板未封",v.limit_count?v.sealed+" / "+v.opened:"—",v.limit_count?"涨停价覆盖 "+v.limit_count+" 只":"无涨停价依据")+
    '</section></div>'+
    (batch.excluded?.length?'<details class="panel data-panel"><summary>未进入当日核价的证券 · '+batch.excluded.length+' 只</summary>'+
      batch.excluded.map(x=>'<p>'+esc(x.name)+' · '+esc(code(x))+' · '+esc(x.reason)+'</p>').join("")+'</details>':"")+
    (c?.indexes.length?'<section class="panel indexes">'+c.indexes.map(i=>metric(i.name,price(i.close)+" · "+i.pct+"%",moneyShort(i.amount))).join("")+'</section>':"")+
    '<section class="panel sector-panel"><div class="section-head"><h2>板块表现</h2><small>本批成分等权 · 不外推至全板块</small></div>'+
    (c?'<p class="muted">成分生效 '+esc(stamp(c.membership_at))+' · '+attribution(c)+'</p>':'')+
    '<div class="sector-line head"><span>板块 / 覆盖</span><span>平均涨跌</span><span>涨 · 平 · 跌</span><span>成交额</span><span>涨停 / 触板未封</span><span>本批涨幅领先</span></div>'+
    data.map((g,i)=>{
      const leader=batch.rows.find(s=>s.entity_id===g.leader);
      return '<details><summary class="sector-line"><b>'+esc(g.name)+'<small>'+g.count+" / "+(g.size??"分母未知")+'</small></b>'+
        '<strong class="'+(Number(g.mean_pct)>0?"up":Number(g.mean_pct)<0?"down":"")+'">'+esc(g.mean_pct)+'%</strong>'+
        '<span>'+g.up+' · '+g.flat+' · '+g.down+balance(g.up,g.flat,g.down,g.count)+'</span><span>'+esc(moneyShort(g.amount))+'</span>'+
        '<span>'+esc(limits(g))+'</span><span>'+esc(leader?.name??"未认定")+icon("down")+'</span></summary>'+
        '<div class="sector-members"><small>相对本批均值 '+esc(g.relative_pct)+' 个百分点 · '+esc(limits(g))+'</small>'+
        batch.rows.filter(r=>g.members.includes(r.entity_id)).map(r=>'<button data-sector-stock="'+batch.rows.indexOf(r)+'">'+
          esc(r.name)+' · '+esc(r.pct)+'% '+badge(r.status)+'</button>').join("")+'</div>'+sectorNews(batch,g.members)+'</details>';
    }).join("")+'</section>';
  loadRotation(batch,view);
  view.onclick=e=>{
    const news=e.target.closest("[data-news-stock]");
    if(news&&batch===run){openStock(batch,batch.rows[Number(news.dataset.newsStock)],4);return;}
    const target=e.target.closest("[data-sector-stock]");
    if(!target||batch!==run)return;
    const row=batch.rows[Number(target.dataset.sectorStock)];
    openStock(batch,row,3);
  };
}
function openStock(batch,row,t=0){
  if(!runs.includes(batch)||!batch.rows.includes(row))return;
  const prior=rememberPage();
  run=batch;reset();selected=row;tab=t;navigate("home",prior);
}
const periods={intraday:"分时","5m":"5分","15m":"15分","30m":"30分","60m":"60分",day:"日",week:"周",month:"月",quarter:"季",year:"年"};
let chartBasis="unadjusted";
const basisNames={unadjusted:"不复权",forward:"前复权",backward:"后复权"};
let refreshLaterPrices;
function wireLaterPrices(batch,row){
  const panel=$("later-quotes"), box=$("price-progress");
  let request=null, recheck=false;
  const visible=()=>{
    if(exiting||!panel.isConnected||!panel.open||row!==selected||batch!==run||section!=="home")return false;
    if(document.hidden&&batch.mode==="daily"){recheck=true;return false;}
    return true;
  };
  const point=(label,item)=>`<p><b>${label} · ${price(item.price)} 元</b>　当日 ${signed(item.day_pct)}
      ${item.change_pct!=null?"<br>入选后原价变化 "+signed(item.change_pct):""}</p>
      <small>${esc(item.source)} · 源 ${esc(stamp(item.source_time))} · 接收 ${esc(stamp(item.received_time))}</small>
      ${item.unavailable?"<p>暂不比较 · "+esc(item.unavailable)+"</p>":""}`;
  async function read(changed){
    if(!visible())return;
    request?.abort();
    const own=new AbortController();
    request=workspaceRequest=own;
    if(changed)box.textContent="正在核对同股后续原价…";
    try{
      const query=new URLSearchParams({signal:row.signal_id,snapshot:row.snapshot_id});
      const response=await apiFetch("/api/session?"+query,{signal:own.signal,cache:"no-store"});
      if(!response.ok)throw Error();
      const data=await response.json();
      if(own.signal.aborted||!visible())return;
      if(data.entity_id!==row.entity_id||data.signal_id!==row.signal_id||data.snapshot_id!==row.snapshot_id||
         data.trade_date!==batch.trade_date||data.mode!==batch.mode)throw Error();
      const later=data.close, tape=data.observation;
      recheck=!!tape;
      const source=data.mode==="daily"?"后续已核收盘":data.mode==="historical"?"历史后续收盘":"合成后续收盘";
      box.innerHTML=`<p class="muted">原判 ${esc(stamp(batch.as_of))} · 不复权价格对照，仅供复核</p>
        ${tape?point(tape.kind==="matched"?"开盘撮合":"盘中成交",tape)+
          `<p>${esc(tape.phase)} · ${esc(clock(tape.checked_at))} 核对 · ${tape.timely?"当时已核时效":"仅供基础观察"}</p>
           ${tape.reasons.length?"<p>"+esc(tape.reasons.join(" · "))+"</p>":""}`:""}
        ${data.session_note?"<p>"+esc(data.session_note)+"</p>":""}
        ${later?point(source,later):'<p class="muted">暂无可对照的后续收盘价。</p>'}`;
    }catch{
      if(!own.signal.aborted&&visible()){
        recheck=true;
        box.textContent="无法核对后续报价。请检查留档，重新展开查看。";
      }
    }finally{
      if(request===own)request=null;
    }
  }
  // Only an open daily comparison can have a live quote. Its validity may
  // change without a new capture, so ask the server on the paired heartbeat.
  refreshLaterPrices=changed=>{
    if(batch.mode==="daily"&&(changed||recheck&&!request))read(changed);
  };
  panel.ontoggle=()=>{
    request?.abort();
    box.replaceChildren();
    if(panel.open)read(true);
  };
}
function renderChart(batch,row){
  clearChart();
  const requested=period, basis=chartBasis, holder=$("evidence"), request=new AbortController();
  chartRequest=request;
  holder.innerHTML='<div class="periods price-basis">'+Object.entries(basisNames).map(([key,name])=>
    '<button data-basis="'+key+'" aria-pressed="'+(key===basis)+'">'+name+'</button>').join("")+
    '</div><div class="periods timeframes">'+Object.entries(periods).map(([key,name])=>
    '<button data-period="'+key+'" aria-pressed="'+(key===requested)+'">'+name+'</button>').join("")+'</div><div id="plot" aria-live="polite"><p class="muted">读取同一证券的留档…</p></div>';
  const output=$("plot");
  holder.querySelector(".price-basis").onclick=e=>{
    if(chartRequest===request&&e.target.dataset.basis===basis)return;
    if(e.target.dataset.basis){chartBasis=e.target.dataset.basis;renderChart(batch,row);}
  };
  holder.querySelector(".timeframes").onclick=e=>{
    if(chartRequest===request&&e.target.dataset.period===requested)return;
    if(e.target.dataset.period){period=e.target.dataset.period;renderChart(batch,row);}
  };
  const query=new URLSearchParams({signal:row.signal_id,snapshot:row.snapshot_id,period:requested,basis});
  apiFetch("/api/chart?"+query,{cache:"no-store",signal:request.signal}).then(response=>{
    if(!response.ok)throw Error();
    return response.json();
  }).then(series=>{
    if(chartRequest!==request||!holder.isConnected)return;
    if(series.entity_id!==row.entity_id||series.basis!==basis||series.period!==requested||series.trade_date!==batch.trade_date||
        series.as_of!==batch.as_of||series.mode!==batch.mode)throw Error();
    drawSeries(series,output,batch,row);
  }).catch(()=>{if(chartRequest===request)output.textContent="本批图表读取失败，请重新读取留档。";})
    .finally(()=>{if(chartRequest===request)chartRequest=null;});
}
function drawSeries(series,output,batch,row){
  const notes=series.notes.map(t=>'<p class="muted">'+esc(t)+'</p>').join("");
  if(!series.points.length){output.innerHTML=(notes||'<p class="empty">暂无可用记录</p>')+chartSupplement(series);return;}
  const minute=series.period==="intraday"||series.period.endsWith("m");
  const all=series.points, n=all.length;
  let offset=Math.max(0,n-(minute?240:90));
  if(series.research){
    output.innerHTML='<div class="chart-head"><small>未复权日 K · 元</small><span><button id="earlier">更早</button> <button id="later">更近</button></span></div><div id="chart-svg"></div><div id="chart-values"></div>'+notes;
  }else{
  const sector=batch.market_view.sectors.find(g=>g.name===row.sector);
  const comparison=(batch.context?.indexes||[]).map(i=>esc(i.name)+" "+esc(i.pct)+"%").join(" · ");
  output.innerHTML='<p class="muted">当日收盘对照 · 本股 '+esc(row.pct)+'% · 板块样本 '+esc(sector.mean_pct)+'%'+
    (comparison?' · '+comparison:'')+'</p><div class="chart-head"><small>'+basisNames[series.basis]+' · 元</small><span><button id="earlier">更早</button> <button id="later">更近</button></span></div>'+
    '<div id="chart-svg"></div><div id="chart-values"></div>'+notes+chartSupplement(series);
  }
  function paint(){
    const data=all.slice(offset,offset+(minute?240:90)), size=data.length;
    $("earlier").disabled=offset===0;$("later").disabled=offset+size>=n;
    const values=data.flatMap(p=>[p.high,p.low,p.close,p.ma5,p.ma10,p.ma20]).filter(v=>v!==null).map(Number);
    let low=Math.min(...values),high=Math.max(...values);
    const padding=Math.max((high-low)*0.08,0.01);
    high+=padding;low-=padding;
    const peak=Math.max(1,...data.map(p=>Number(p.volume)));
    const x=i=>6+(i+.5)*408/size, y=v=>8+160*(high-v)/(high-low), w=Math.min(12,300/size);
    const label=t=>series.research?t:minute?clock(t).slice(0,5):stamp(t).slice(0,10);
    let html='<svg viewBox="0 0 498 248" role="img" aria-label="'+periods[series.period]+'线价格，按左右键查看各期明细" tabindex="0">';
    for(let i=0;i<=4;i++){
      const pos=8+i*40;
      html+='<path d="M6 '+pos+'H414" stroke="#e9eff4"/><text x="493" y="'+(pos+4)+'" text-anchor="end">'+price(high-i*(high-low)/4)+'</text>';
    }
    html+='<text x="6" y="241">'+label(data[0].time)+'</text><text x="414" y="241" text-anchor="end">'+label(data[size-1].time)+'</text>';
    const line=(field,color,onlyClose)=>{
      let d="",link=false;
      for(const [i,p] of data.entries()){
        if(p[field]==null||(onlyClose&&p.open!==null&&series.period!=="intraday")){link=false;continue;}
        d+=(link&&!p.break_before?"L":"M")+x(i)+" "+y(p[field]);
        link=true;
      }
      return '<path d="'+d+'" stroke="'+color+'" stroke-width="1.7" fill="none"/>';
    };
    for(const [i,p] of data.entries()){
      const color=p.open==null?"#167489":Number(p.close)>=Number(p.open)?"#c53741":"#068366";
      if(p.open===null||series.period==="intraday"||!p.complete){
        html+='<circle cx="'+x(i)+'" cy="'+y(p.close)+'" r="'+(p.complete?2.5:3)+'" fill="'+(p.complete?"#167489":"#fff")+'" stroke="#167489"/>';
      }else{
        html+='<path stroke="'+color+'" d="M'+x(i)+' '+y(p.high)+'V'+y(p.low)+'"/><rect x="'+(x(i)-w/2)+'" width="'+w+'" y="'+Math.min(y(p.open),y(p.close))+'" height="'+Math.max(1,Math.abs(y(p.open)-y(p.close)))+'" fill="'+color+'"/>';
      }
      if(!minute&&series.period==="day"){
        const markers=series.markers.filter(m=>m.trade_date===label(p.time));
        if(markers.some(m=>m.kind==="announcement"))
          html+='<circle cx="'+x(i)+'" cy="176" r="3.5" fill="#ae641a"><title>当日公告</title></circle>';
        if(markers.some(m=>m.title==="原判入选"))
          html+='<path fill="#007e75" d="M'+x(i)+' 167 l-4 6 h8 z"><title>原判入选</title></path>';
      }
      if(p.volume!==null)html+='<rect fill="'+color+'" opacity=".52" x="'+(x(i)-w/2)+'" width="'+w+'" y="'+(221-38*p.volume/peak)+'" height="'+(38*p.volume/peak)+'"/>';
    }
    html+=line("close","#167489",true)+line("ma5","#ca8621")+line("ma10","#496aec")+line("ma20","#9858b2")+
      '<path id="cross" d="M0 6V222" stroke="#8291a0" stroke-dasharray="3,4"/></svg>';
    $("chart-svg").innerHTML=html;
    let current=-1;
    function show(i){
      i=Math.min(size-1,Math.max(0,i));
      if(i===current)return;
      current=i;
      const p=data[i], f=s=>s==null?"—":price(s);
      $("cross").setAttribute("transform","translate("+x(i)+" 0)");
      $("chart-values").innerHTML='<b>'+esc(series.research?p.time:stamp(p.time))+(p.complete?"":" · 区间不完整")+'</b><p>开 '+f(p.open)+' · 高 '+f(p.high)+' · 低 '+f(p.low)+' · 收 '+f(p.close)+'</p>'+
        '<p>量 '+(p.volume==null?"缺失":esc(p.volume)+" 股")+' · 额 '+esc(moneyShort(p.amount))+'</p>'+
        '<p class="averages"><span>MA5 '+f(p.ma5)+'</span><span>MA10 '+f(p.ma10)+'</span><span>MA20 '+f(p.ma20)+'</span></p>'+
        (series.basis!=="unadjusted"?'<p>同期原收盘 '+f(p.raw_close)+' 元</p>':'')+
        (p.volume_ma5||p.amount_ma5?'<p>五期均量 '+f(p.volume_ma5)+' 股 · 均额 '+esc(moneyShort(p.amount_ma5))+'</p>':'')+
        (series.research?'<p>较前一根收盘 '+researchChange(p)+'</p>':'')+
        '<small>来源 '+esc(p.source)+' · '+(p.source_time?esc(stamp(p.source_time)):"发布时间缺失")+'<br>接收 '+(p.received_time?esc(stamp(p.received_time)):"时间缺失")+
        (p.close_source&&p.close_source!==p.source?'<br>核准收盘 '+esc(p.close_source)+' · '+esc(stamp(p.close_source_time)):'')+'</small>';
    }
    const canvas=$("chart-svg").firstChild;
    canvas.onpointermove=canvas.onpointerdown=e=>{
      const box=canvas.getBoundingClientRect();
      show(Math.floor((((e.clientX-box.left)/box.width)*498-6)*size/408));
    };
    canvas.onkeydown=e=>{if(["ArrowLeft","ArrowRight"].includes(e.key)){e.preventDefault();show(current+(e.key==="ArrowLeft"?-1:1));}};
    show(size-1);
  }
  $("earlier").onclick=()=>{offset=Math.max(0,offset-90);paint();};
  $("later").onclick=()=>{offset=Math.min(Math.max(n-90,0),offset+90);paint();};
  paint();
}
