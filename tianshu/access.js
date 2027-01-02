"use strict";
let accessState, accessTimer, deviceRequest, pausedView, exiting=false;
function sessionView(info=accessState){return info?.view_id||info?.expires_at}
async function checkRenewal(info){
  if(!info?.renewable||!info.renew_due||exiting)return info;
  const response=await sendAccess("renew-device",{});
  if(!response.ok)throw Error();
  // The replacement stays in the browser's HttpOnly cookie jar. A second
  // authenticated read confirms delivery before the prior value is retired.
  const ack=await fetch("/api/access",{cache:"no-store",credentials:"same-origin",redirect:"error"});
  if(!ack.ok)throw Error();
  const updated=await ack.json();
  if(updated.state!=="paired"||updated.view_id!==info.view_id)throw Error();
  return updated;
}
function expiryLabel(info){
  return (info.renewable?"可信设备 · 使用期间自动续期 · 当前凭证截至 ":"临时会话 · 有效至 ")+stamp(info.expires_at)+"（北京）";
}
function pauseWorkspace(){
  // An unchanged capture can expire while the tab is hidden or offline.
  // Pause this tab's reads only. The server continues collecting.
  if(!pausedView&&(section==="session"||section==="tracking"||
      section==="lookup"&&lookupScope==="session")){
    pausedView=rememberPage();
    workspaceRequest?.abort();
    clearTimeout(workspaceTimer);workspaceTimer=null;
    $("workspace-view").hidden=true;
  }
  $("device-dialog").close();
  $("app-window").hidden=true;
}
function leaveWorkspace(){
  if(exiting)return;
  exiting=true;
  deviceRequest?.abort();
  $("device-dialog").close();
  $("app-window").hidden=true;
  clearTimeout(accessTimer);
  clearTimeout(workspaceTimer);
  clearTimeout(expiryTimer);
  workspaceRequest?.abort();
  loadRequest?.abort();
  clearChart();
  location.replace("/");
}
async function apiFetch(url,options){
  const res=await fetch(url,{...options,credentials:"same-origin",redirect:"error"});
  if(res.status===401||res.status===403)leaveWorkspace();
  return res;
}
async function sendAccess(action,body){
  return fetch("/api/"+action,{method:"POST",cache:"no-store",credentials:"same-origin",redirect:"error",
    headers:{"Content-Type":"application/json","X-Tianshu-Local":"1"},body:JSON.stringify(body)});
}
async function checkDevice(){
  clearTimeout(accessTimer);
  if(exiting||document.hidden||accessState?.state!=="paired")return;
  deviceRequest?.abort();
  const request=new AbortController();
  deviceRequest=request;
  try{
    const res=await apiFetch("/api/access",{cache:"no-store",signal:request.signal});
    if(!res.ok)throw Error();
    const info=await checkRenewal(await res.json());
    if(exiting||request.signal.aborted||document.hidden)return;
    if(info.state!=="paired"||sessionView(info)!==sessionView())return leaveWorkspace();
    accessState=info;
    if($("device-expiry"))$("device-expiry").textContent=expiryLabel(info);
    $("private-gate").hidden=true;
    $("app-window").hidden=false;
    followArchive(info.heads,pausedView);
    pausedView=null;
  }catch{
    if(exiting||request.signal.aborted||document.hidden)return;
    pauseWorkspace();
    $("private-gate").hidden=false;
    $("pair-form").hidden=true;
    $("pair-message").textContent="暂时无法核对设备，已暂停显示。连接恢复后将自动核对。";
  }
  accessTimer=setTimeout(checkDevice,30000);
}
async function startAccess(){
  try{
    const res=await fetch("/api/access",{cache:"no-store",credentials:"same-origin",redirect:"error"});
    if(!res.ok)throw Error();
    accessState=await checkRenewal(await res.json());
    if(accessState.state==="locked"){
      $("private-gate").hidden=false;
      const fixed=location.origin==="http://127.0.0.1:18347"||location.protocol==="https:";
      $("pair-duration").textContent=fixed?"信任本人设备，长期登录并自动续期":"信任此浏览器 14 天";
      $("pair-code").focus();
      return;
    }
    const paired=accessState.state==="paired";
    if(!paired&&accessState.state!=="demo")throw Error();
    $("app-window").hidden=false;
    $("sign-out").hidden=!paired;
    $("device-details").innerHTML=paired?`<p><b>${esc(accessState.device)}</b> · 此设备已配对</p>
      <p id="device-expiry" class="muted">${esc(expiryLabel(accessState))}</p>
      <p>在本人终端管理其他设备、撤权或恢复。配对不授予批准策略、发送、交易或发布权限。</p>`:
      "<p>独立合成样例，未连接私有资料库。</p>";
    if(paired){
      accessTimer=setTimeout(checkDevice,30000);
      restoreReceiptPage();
    }
    load();
  }catch{
    $("app-window").hidden=true;
    $("private-gate").hidden=false;
    $("pair-form").hidden=true;
    $("pair-message").textContent="暂时无法核对电脑上的工作台服务，请检查后刷新。";
  }
}
document.addEventListener("DOMContentLoaded",()=>{
  $("settings").onclick=()=>{
    $("device-dialog").showModal();
    $("channel-tools").hidden=accessState?.state!=="paired";
    if(!$("channel-tools").hidden)sourceHealth();
  };
  const draft=$("private-draft"),note=$("draft-note"),out=$("draft-text");
  draft.hidden=location.origin!=="http://127.0.0.1:18347";
  draft.oninput=()=>{
    out.hidden=true;out.value="";
    const other=$("draft-host").value!=="local";
    $("draft-local").hidden=other;
    note.textContent=other?"未切换。须查明旧端停发、在途回执及防重记录，核准新端后方可迁移。本机不提供远端接管。":"";
  };
  $("draft-build").onclick=()=>{
    draft.oninput();
    if(draft.hidden||$("draft-local").hidden||accessState?.state!=="paired")return;
    const end=$("draft-end").value,limit=$("draft-limit").value;
    const quiet=$("draft-quiet").value.trim().split(/\s+/).filter(Boolean);
    const topics=Array.from(draft.querySelectorAll("input:checked"),e=>e.value);
    if(!end||!(Date.parse(end+":00+08:00")>Date.now())||!/^[1-9]\d*$/.test(limit)||!Number.isSafeInteger(Number(limit))||
       quiet.some(q=>!/^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$/.test(q)||q.slice(0,5)===q.slice(6))){
      note.textContent="请核对北京到期时间、正整数上限及静默时段。";return;
    }
    out.value=["TS1",end,limit,quiet.join(","),topics.join(",")].join("/");
    out.hidden=false;out.select();
    note.textContent="复制上方草稿，在 TS-Feishu.cmd 选 1，经本人核验后粘贴到到期时间栏。尚未更改绑定或启用发送。";
  };
  $("channel-tools").querySelectorAll(":scope > button").forEach((b,i)=>b.onclick=()=>{
    if(i<2&&!draft.hidden)draft.open=true;
    $("channel-guide").textContent="本人电脑打开 TS-Feishu.cmd，"+[
      "选择 1 配置，逐项核对转发许可、限额、静默与到期时间。",
      "先选择 2 单独撤销，成功后重新打开并选择 1 重新授权。撤销后旧授权立即失效。",
      "选择 2 撤销，原通知记录保留。",
      "选择 3 查看本机绑定状态、到期时间和每日上限。",
      "选择 4 暂停。已在途的请求仍须核对结果。",
      "选择 5 仅恢复原端绑定，旧授权不会恢复。",
      "先选择 4 暂停并确认原前台进程停止。在本人飞书应用更换密钥后，选择 5 恢复原端绑定，下次单独授权时再隐藏输入新密钥。天枢不保存密钥。"
    ][i]+"仅在本机终端验证本人口令，网页不接收凭据。";
  });
  $("close-settings").onclick=()=>$("device-dialog").close();
  $("pair-form").onsubmit=async e=>{
    e.preventDefault();
    $("pair-submit").disabled=true;
    $("pair-message").textContent="正在核对一次性配对码…";
    try{
      const pending=sendAccess("pair",{code:$("pair-code").value,trusted:$("pair-trusted").checked});
      $("pair-code").value="";
      const res=await pending;
      if(!res.ok)throw Error();
      const check=await fetch("/api/access",{cache:"no-store",credentials:"same-origin",redirect:"error"});
      if(!check.ok||(await check.json()).state!=="paired"){
        $("pair-message").textContent="浏览器未保留设备会话，请核对安全 Cookie 支持后重新配对。";
        return;
      }
      location.replace("/");
    }catch{
      $("pair-message").textContent="配对没有生效，请检查电脑上的工作台服务或生成新的配对码。";
    }finally{$("pair-submit").disabled=false;}
  };
  $("sign-out").onclick=async()=>{
    $("sign-out").disabled=true;
    try{
      const res=await sendAccess("logout",{});
      if(!res.ok&&res.status!==401)throw Error();
      leaveWorkspace();
    }catch{
      $("access-message").textContent="退出未获确认，请检查电脑上的工作台服务或从终端撤销此设备。";
      $("sign-out").disabled=false;
    }
  };
});
document.addEventListener("visibilitychange",()=>{
  if(accessState?.state!=="paired")return;
  if(document.hidden){
    pauseWorkspace();
    clearTimeout(accessTimer);
    deviceRequest?.abort();
  }else checkDevice();
});
window.addEventListener("pageshow",e=>{if(e.persisted)leaveWorkspace();});
