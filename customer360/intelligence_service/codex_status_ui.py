CODEX_STATUS_SCRIPT = r"""
let codexStatusTimer=null,codexStatusView=0;
function codexWindow(label,w,stale){
 if(!w)return `<div class="fact"><small>${esc(label)}</small><strong>Unavailable</strong></div>`;
 const minutes=w.duration_minutes, name=minutes===10080?'Weekly':minutes===300?'5-hour':minutes?`${minutes/60} hour`:label;
 const remaining=Math.max(0,100-w.used_percent);
 const reset=w.resets_at?new Date(w.resets_at*1000).toLocaleString():'Not reported';
 const expired=w.resets_at&&w.resets_at*1000<=Date.now();
 return `<div class="fact"><small>${esc(name)} window${stale||expired?' · last reported':''}</small><strong>${remaining.toFixed(0)}% remaining</strong>
 <progress max="100" value="${remaining}" aria-label="${esc(name)} remaining"></progress><div class="muted">Resets: ${esc(reset)}</div>${expired?'<div class="muted">Awaiting an updated window from Codex.</div>':''}</div>`;
}
async function showCodexStatus(){
 if(!activateTab('codex'))return;clearTimeout(codexStatusTimer);const view=++codexStatusView;++traceLoad;++guidanceLoad;
 document.getElementById('adminContent').innerHTML=`<div class="section-heading"><div><h2>Codex Status</h2><p class="muted">Bot runtime · updates automatically every 30 seconds. Account limits are shared across usage of the same subscription.</p></div><button onclick="showCodexStatus()">Refresh</button></div><div id="codexStatusBody" aria-live="polite">Loading status…</div>`;
 async function load(){
  try{const data=await api('/access/api/codex-status');if(view!==codexStatusView)return;
   document.getElementById('codexStatusBody').innerHTML=data.workers.length?data.workers.map(w=>`<div class="card"><div class="topline"><h3>Customer360 bot</h3><span class="pill ${w.stale?'':w.connection==='connected'?'ok':''}">${w.stale?'Stale — worker not reporting':w.connection==='connected'?'App server connected':'App server unavailable'}</span></div>
    <p class="muted">Last received: ${esc(new Date(w.updated_at).toLocaleString())}</p>
    <div class="facts"><div class="fact"><small>Configured bot model</small><strong>${esc(w.model||'Codex default')}</strong></div><div class="fact"><small>Account</small><strong>${esc({signed_in:'Signed in',signed_out:'Signed out',unknown:'Unavailable'}[w.authentication])}</strong><div class="muted">Plan: ${esc(w.plan||'Not reported')}</div></div><div class="fact"><small>Active bot turns</small><strong>${fmt(w.active_turns)}</strong></div></div>
    ${w.stale?'<p class="error">This is the last received status. It does not confirm the bot is currently available.</p>':''}
    ${w.limits_status==='unavailable'?'<p class="error">Usage limits are unavailable. No remaining allowance is assumed.</p>':''}
    ${w.limits.map(b=>`<h3>${esc(b.name)}</h3><div class="facts">${b.primary?codexWindow('Primary',b.primary,w.stale):''}${b.secondary?codexWindow('Secondary',b.secondary,w.stale):''}${!b.primary&&!b.secondary?'<p>No quota windows reported.</p>':''}</div>`).join('')}</div>`).join(''):'<div class="empty">Waiting for the bot’s first status report.</div>';
  }catch(e){if(view!==codexStatusView)return;document.getElementById('codexStatusBody').innerHTML='<div class="error">Status could not be refreshed. Retrying automatically.</div>';}
  if(view===codexStatusView)codexStatusTimer=setTimeout(load,30000);
 }
 load();
}
"""
