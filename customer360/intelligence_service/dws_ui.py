DWS_SCRIPT = r'''
let dwsTimer=null;
function dwsDate(value){if(!value)return 'Not provided by DingTalk';const date=new Date(value);return Number.isNaN(date.valueOf())?'Not provided by DingTalk':date.toLocaleString()}
async function showDwsConnections(){
  if(!activateTab('connections'))return;
  clearTimeout(dwsTimer);
  shell(automationMe,`<div class="card"><h2>My connections</h2>
    <p>Connect your own DingTalk account so Customer360 can search and read messages, group files and company documents you can access.</p>
    <p class="muted">Your connection is private to your account. DWS access here is for reading and analysis.</p>
    <p>In private chats, Customer360 can retrieve sources you can access. When you request history in a group, your connection can retrieve only that group’s messages and their resources.</p>
    <div id="dwsStatus">Loading connection…</div><div id="dwsMessage" role="status"></div>
    <p class="muted">Short-lived access tokens refresh automatically while your DingTalk authorization remains valid. Refresh authorization can last up to 30 days; the expiry reported by DWS appears below. Reconnect when it expires or is revoked.</p>
    <button class="secondary" onclick="location.href='/access'">Back to Customer360</button></div>`);
  await refreshDws();
}
async function refreshDws(){
  const node=document.getElementById('dwsStatus');if(!node)return;
  try{
    const value=await api('/access/api/dws');if(!document.getElementById('dwsStatus'))return;
    const account=value.account||{},login=value.login||{};
    let html=value.status==='connected'?`<p><strong>Connected</strong> · ${esc(account.userName)} · ${esc(account.corpName)}</p>
      <p>Access token expires: ${esc(dwsDate(account.expiresAt))}<br>Refresh authorization expires: ${esc(dwsDate(account.refreshExpAt))}</p>`:
      `<p>${esc(value.status==='reconnect_required'?'Reconnect required':value.status==='unavailable'?'Temporarily unavailable':'Not connected')}</p>`;
    if(['starting','awaiting_authorization'].includes(login.status)){
      html+=`<p>Complete DingTalk authorization with the same account you use for Customer360.</p>`;
      if(login.authorization_url)html+=`<p><a class="button" href="${esc(login.authorization_url)}" target="_blank" rel="noopener noreferrer">Open DingTalk authorization</a></p>`;
      else html+='<p>Preparing your secure sign-in link…</p>';
      if(login.verification_code)html+=`<p>If DingTalk asks for a device code, enter: <strong>${esc(login.verification_code)}</strong></p>`;
      dwsTimer=setTimeout(refreshDws,2000);
    }else{
      if(login.error)html+=`<p class="error">${esc(login.error)}</p>`;
      html+=`<button onclick="connectDws(this)">${value.status==='connected'?'Reconnect DingTalk':'Connect DingTalk'}</button>`;
    }
    if(value.status==='connected'||['starting','awaiting_authorization'].includes(login.status))html+='<button class="secondary" onclick="disconnectDws(this)">Disconnect</button>';
    node.innerHTML=html;
  }catch(e){error(e,'dwsMessage')}
}
async function connectDws(button){button.disabled=true;try{await api('/access/api/dws/connect',{method:'POST',body:'{}'});await refreshDws()}catch(e){error(e,'dwsMessage');button.disabled=false}}
async function disconnectDws(button){button.disabled=true;try{clearTimeout(dwsTimer);await api('/access/api/dws',{method:'DELETE'});await refreshDws()}catch(e){error(e,'dwsMessage');button.disabled=false}}
'''
