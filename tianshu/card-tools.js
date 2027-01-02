"use strict";
document.addEventListener("DOMContentLoaded",()=>{
  const root=document.querySelector("main.shell"),tools=document.getElementById("card-tools");
  if(!root||!tools)return;
  tools.innerHTML='<select aria-label="快速定位"><option>快速定位</option></select><button type="button">全部展开</button><button type="button">全部折叠</button>';
  const [jump,expand,collapse]=tools.children;
  const memory=new Map();
  let cards=[],frame=0;
  function pref(key,value){
    key="tianshu.card.v1."+key;
    if(value!=null)memory.set(key,value?"1":"0");
    try{
      if(value!=null)localStorage.setItem(key,memory.get(key));
      return memory.get(key)??localStorage.getItem(key);
    }catch{return memory.get(key)}
  }
  function show(c,opened,save=true){
    if(c.native)c.node.open=opened;
    else{
      c.node.classList.toggle("ts-folded",!opened);
      c.button.setAttribute("aria-expanded",String(opened));
      c.button.textContent=(opened?"收起 · ":"展开 · ")+c.title;
    }
    if(save)pref(c.key,opened);
    if(!opened&&!c.native&&c.summary)c.button.textContent+=" · "+c.summary;
  }
  function label(el){
    const h=el.querySelector(":scope > summary,:scope > h2,:scope > h3,:scope > .section-head h2,:scope > .section-head b");
    return (h?.textContent||el.getAttribute("aria-label")||"").trim().slice(0,52);
  }
  function scan(){
    frame=0;
    observer.disconnect();
    try{
      cards=[];
      const ids=new Map();
      const nodes=root.querySelectorAll(".panel:not(.receipts),.receipts > section,.receipts > details,.receipts > .cycle-view,#workspace-view > section,#market-view > section,#history-panel > section,#news-summary,#combined,[data-card-id]");
      for(const node of nodes){
        if(node.closest("[hidden]")||node.closest("dialog")||!node.childElementCount)continue;
        const native=node.tagName==="DETAILS";
        const title=(node.classList.contains("cycle-view")?"短线情绪周期 · 近 20 日与历史回看":label(node))||({summary:"结果汇总",stocks:"证券名单",details:"判定详情","news-summary":"近期情报",combined:"综合选中池"})[node.id];
        if(!title)continue;
        const group=node.closest("[id]")?.id||"panel";
        const stem=node.id||title.split(/[·（\d]/)[0].trim()||"card";
        // Persist layout bits only. No security names, queries or report contents in storage.
        let hash=0;
        for(const ch of stem)hash=(31*hash+ch.charCodeAt(0))|0;
        const base=section+"."+group+"."+hash;
        const seq=ids.get(base)||0;ids.set(base,seq+1);
        const legacy=base+"."+seq;
        const stable=node.dataset.cardId||node.id;
        const key=stable?section+".id."+stable:legacy;
        let button=node.querySelector(":scope > .ts-fold");
        if(!native&&!button){
          button=document.createElement("button");button.type="button";button.className="ts-fold";
          node.prepend(button);
        }
        const lead=node.querySelector(":scope > p,:scope > small")?.textContent.trim()||"";
        const summary=/风险|只|条|缺证|待核|过期|未核|暂停/.test(lead)?lead.slice(0,72):"";
        const c={node,native,key,title,button,summary};
        cards.push(c);
        if(node.dataset.foldKey!==key||(!native&&!button.hasAttribute("aria-expanded"))){
          node.dataset.foldKey=key;
          const saved=pref(key)??(stable?pref(legacy):null);
          const primary=section==="overview"&&!native||["stocks","details","combined","summary"].includes(node.id)||
            node.classList.contains("cycle-view")&&!native||/接力优选|布林威廉|综合策略/.test(title);
          show(c,saved==null?(primary||native&&node.open):saved==="1",false);
        }
        if(!native){
          button.onclick=()=>show(c,node.classList.contains("ts-folded"));
          if(node.classList.contains("ts-folded")){
            button.textContent="展开 · "+title+(summary?" · "+summary:"");
          }
        }
      }
      const signature=JSON.stringify(cards.map(c=>c.title));
      if(tools.dataset.keys!==signature){
        jump.replaceChildren(new Option("快速定位",""),...cards.map((c,i)=>new Option(c.title,String(i))));
        tools.dataset.keys=signature;
      }
      tools.hidden=!cards.length;
    }finally{observer.observe(root,{childList:true,subtree:true,attributes:true,attributeFilter:["hidden"]})}
  }
  function schedule(){if(!frame)frame=requestAnimationFrame(scan)}
  const observer=new MutationObserver(schedule);
  expand.onclick=()=>cards.forEach(c=>show(c,true));
  collapse.onclick=()=>cards.forEach(c=>show(c,false));
  jump.onchange=()=>{
    if(!jump.value)return;
    const c=cards[Number(jump.value)];
    for(const a of cards)if(a.node.contains(c.node))show(a,true);
    c.node.scrollIntoView({block:"start"});jump.value="";
  };
  root.addEventListener("toggle",e=>{
    const c=cards.find(c=>c.native&&c.node===e.target);
    if(c)pref(c.key,c.node.open);
  },true);
  scan();
});
