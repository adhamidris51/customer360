"""Session debugger UI, kept separate from access-management forms."""

from markdown_it import MarkdownIt

# Raw HTML and remote images are not rendered from employee/model content.
_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")


def render_usage_markdown(text: str) -> str:
    return _MARKDOWN.render(text)


USAGE_SCRIPT = r"""
let traceData=null,traceRows=[],traceLoad=0;
let sessionData=null,sessionDetails=[];
let usagePeriod='ytd',overviewLoad=0;
async function adminUsage(){if(!activateTab('usage'))return;++guidanceLoad;document.getElementById('adminContent').innerHTML=`<div class="usage-heading"><h2>Usage & Audit</h2>
    <div class="toolbar"><div><label>Search user, Staff ID or message</label><input id="usageSearch" placeholder="Search session history"></div>
    <div><label>Contains request with status</label><select id="usageStatus"><option value="">All statuses</option><option value="completed">Completed</option><option value="failed">Failed</option><option value="running">Running</option><option value="rate_limited">Rate limited</option></select></div>
    <button onclick="loadUsage()">Search</button></div></div><div class="toolbar"><div><label for="usagePeriod">Summary period (cards only)</label><select id="usagePeriod" onchange="usagePeriod=this.value;loadUsageOverview()">${[['7','Last 7 days'],['30','Last 30 days'],['90','Last 90 days'],['ytd','Year to date'],['all','All recorded history']].map(([value,label])=>`<option value="${value}" ${usagePeriod===value?'selected':''}>${label}</option>`).join('')}</select></div></div><div id="usageOverview"></div><div class="usage-layout" id="usageLayout"><aside id="usageTurns"></aside><section id="usageConversation"><div class="empty">Select a session to view its requests.</div></section></div><div id="message"></div>`;loadUsageOverview();loadUsage()}
async function loadUsage(offset=0){const generation=++traceLoad;try{const q=document.getElementById('usageSearch').value.trim();const status=document.getElementById('usageStatus').value;
  const data=await api('/access/api/usage/sessions?q='+encodeURIComponent(q)+'&turn_status='+encodeURIComponent(status)+'&offset='+offset);
  if(generation!==traceLoad||document.getElementById('usageTab')?.classList.contains('inactive'))return;
  renderUsageSessions(data,offset);
}catch(e){error(e)}}
async function loadUsageOverview(){const generation=++overviewLoad,period=usagePeriod;const box=document.getElementById('usageOverview');box.textContent='Loading usage totals…';try{
  const query=['ytd','all'].includes(period)?'period='+period:'days='+period;
  const overview=await api('/access/api/usage/overview?'+query);
  if(generation!==overviewLoad||!box.isConnected||document.getElementById('usageTab')?.classList.contains('inactive'))return;
  const label=period==='ytd'?'Year to date':period==='all'?'All recorded history':'Last '+period+' days';
  const s=overview.summary;document.getElementById('usageOverview').innerHTML=`<div class="stats">
    <div class="stat"><small>Requests · ${label}</small><strong>${fmt(s.requests)}</strong></div><div class="stat"><small>Active principals</small><strong>${fmt(s.active_users)}</strong></div>
    <div class="stat"><small>Completed / failed</small><strong>${fmt(s.completed)} / ${fmt(s.failed)}</strong></div><div class="stat"><small>Average latency</small><strong>${ms(s.avg_latency_ms)}</strong></div>
    <div class="stat"><small>Messages</small><strong>${fmt(s.messages)}</strong></div><div class="stat"><small>Model tokens</small><strong>${fmt(s.total_tokens)}</strong></div>
    <div class="stat"><small>First response</small><strong>${ms(s.avg_first_response_ms)}</strong></div><div class="stat"><small>Tool calls</small><strong>${fmt(overview.tools.reduce((a,x)=>a+Number(x.calls||0),0))}</strong></div></div><p class="helper">${esc(label)} · ${overview.start_at?esc(new Date(overview.start_at).toLocaleString('en-GB',{timeZone:'UTC'})):'Earliest retained records'} → ${esc(new Date(overview.end_at).toLocaleString('en-GB',{timeZone:'UTC'}))} UTC. Summary only; session search and pagination are unchanged. Includes recorded chat and automation activity; principals may include group identities. Recorded token totals may be incomplete for older requests; usage is not evidence of sales.</p>`;
}catch(e){if(generation===overviewLoad&&box.isConnected)box.textContent='Could not load usage totals. Change the summary period to retry.'}}
function renderUsageSessions(data,offset){
  const box=document.getElementById('usageTurns');
  box.innerHTML=(data.sessions.map(t=>`<div class="session-list-item" data-session="${esc(t.audit_turn_id)}" role="button" tabindex="0" onkeydown="if(event.key==='Enter')this.click()" onclick="usageSession('${esc(t.audit_turn_id)}')"><div class="turn-head"><div><strong>${esc(t.display_name||t.staff_id)}</strong> <span class="pill">${esc(t.conversation_type)}</span></div>
    <div><span class="pill">${fmt(t.request_count)} requests</span>${Number(t.failed_count)?` <span class="pill warn">${fmt(t.failed_count)} failed</span>`:''}${Number(t.running_count)?' <span class="pill">Request running</span>':''}</div></div><p class="session-preview" dir="auto">${esc(t.request_text||'No input recorded')}</p>
    <div class="helper">${esc(new Date(t.last_received_at).toLocaleString())} · ${fmt(t.tool_call_count)} tool calls${!t.codex_thread_id?' · No Codex session was started':''}</div></div>`).join('')||'<div class="empty">No sessions match this view.</div>')+
    `<div class="trace-nav"><button class="secondary" ${offset===0?'disabled':''} onclick="loadUsage(${Math.max(0,offset-50)})">Previous sessions</button><button class="secondary" ${data.count<50?'disabled':''} onclick="loadUsage(${offset+50})">Next sessions</button></div>`
}

async function usageSession(id){
  const generation=++traceLoad;sessionData=null;sessionDetails=[];
  document.querySelectorAll('.session-list-item').forEach(node=>node.classList.toggle('selected',node.dataset.session===id));
  const box=document.getElementById('usageConversation');
  box.innerHTML='<div class="card">Loading conversation…</div>';document.getElementById('usageLayout')?.classList.add('has-conversation');
  try{
    const data=await api('/access/api/usage/sessions/'+encodeURIComponent(id)+'?include_content=false');
    if(generation!==traceLoad||document.getElementById('usageTab')?.classList.contains('inactive'))return;
    sessionData=data;const first=data.turns[0]||{};
    box.innerHTML=`<div class="trace-nav"><button class="secondary" onclick="closeSession()">← Sessions</button><button class="secondary" id="sessionFocus" onclick="toggleSessionFocus()">Focus view</button><button class="secondary" onclick="refreshSession()">Refresh conversation</button><button onclick="exportSession()">Export session index JSON</button></div>
      <div class="conversation-heading"><span class="pill">CODEX SESSION</span><h2>${esc(first.display_name||first.staff_id||'Conversation')}</h2><p>${fmt(data.turns.length)} requests · ${esc(first.conversation_type||'—')} · chronological order</p></div>
      <div id="sessionConversation">${data.turns.map((t,i)=>`<details class="session-request" ontoggle="loadSessionRequest(this,${i})"><summary class="request-heading"><span class="request-number">${i+1}</span><div><strong>Request ${i+1}</strong><time>${esc(new Date(t.received_at).toLocaleString())}</time><p class="session-preview" dir="auto">${esc(t.messages?.[0]?.message_text||'No input recorded')}</p></div><span class="pill ${t.status==='failed'?'warn':''}">${esc(t.status)}</span></summary><div class="request-content"></div></details>`).join('')}</div>`;
  }catch(e){if(generation===traceLoad)box.innerHTML='<button onclick="adminUsage()">← All sessions</button><div class="error">'+esc(e.message)+'</div>'}
}
function assistantResponse(t){return t.response_html||esc(t.response_text||t.error_text||(runningUsage(t)?'Response in progress…':'No final response recorded.'))}
async function loadSessionRequest(node,index){
  if(!node.open){node.querySelectorAll('.session-activity').forEach(n=>clearTimeout(n.refreshTimer));return}
  if(node.dataset.loaded){const activity=node.querySelector('.session-activity');if(activity?.open)loadSessionActivity(activity,index,true);return}
  if(node.dataset.loading||!sessionData)return;
  const generation=traceLoad;node.dataset.loading='true';const box=node.querySelector('.request-content');box.textContent='Loading request…';
  try{
    const data=await api('/access/api/usage/turns/'+encodeURIComponent(sessionData.turns[index].audit_turn_id)+'?include_trace=false');
    if(generation!==traceLoad||!node.isConnected)return;
    const t={...data.turn,messages:data.messages};sessionData.turns[index]=t;
    box.innerHTML=`<h4>User input</h4>${t.messages.map(m=>`<div class="helper">${m.is_steered?'Follow-up · ':''}${esc(traceTime(m.created_at))}</div><pre class="trace-prose" dir="auto">${esc(m.message_text)}</pre>`).join('')||'<p>No input recorded.</p>'}
      <details class="session-activity" ontoggle="loadSessionActivity(this,${index})"><summary>Iterations & tool calls</summary><div id="sessionActivity${index}"></div></details>
      <h4>Assistant response</h4><div class="markdown-body request-answer" dir="auto">${assistantResponse(t)}</div>
      <div class="helper request-metrics">${esc(t.model||'—')} · ${ms(t.first_response_ms)} first response · ${ms(t.total_latency_ms)} total</div>`;
    node.dataset.loaded='true';
  }catch(e){if(generation===traceLoad&&node.isConnected)box.textContent='Could not load this request. Close and reopen to retry.'}
  finally{delete node.dataset.loading}
}
function closeSession(){++traceLoad;document.getElementById('usageLayout')?.classList.remove('focus-session','has-conversation');sessionData=null;document.getElementById('usageConversation').innerHTML='<div class="empty">Select a session to view its requests.</div>'}
function toggleSessionFocus(){const focused=document.getElementById('usageLayout')?.classList.toggle('focus-session');document.getElementById('sessionFocus').textContent=focused?'Exit focus':'Focus view'}
function refreshSession(){if(sessionData)usageSession(sessionData.anchor_turn_id)}
const runningUsage=t=>['accepted','running'].includes(t.status);
async function loadSessionActivity(node,index,refresh=false){
  clearTimeout(node.refreshTimer);
  if(!node.open||!node.closest('.session-request')?.open||node.dataset.loading||(!refresh&&node.dataset.loaded&&!runningUsage(sessionData?.turns[index]||{})))return;
  const generation=traceLoad;
  if(!sessionData||!node.isConnected||document.getElementById('usageTab')?.classList.contains('inactive'))return;
  node.dataset.loading='true';
  const target=node.querySelector('div');
  if(!node.dataset.loaded)target.textContent='Loading tool activity…';
  let retry=runningUsage(sessionData.turns[index]);
  try{
    const data=await api('/access/api/usage/turns/'+encodeURIComponent(sessionData.turns[index].audit_turn_id));
    if(generation!==traceLoad||!node.isConnected)return;
    retry=runningUsage(data.turn);sessionData.turns[index]={...sessionData.turns[index],...data.turn,messages:data.messages};
    sessionDetails[index]={data,rows:makeTraceRows(data)};
    if(!node.dataset.loaded){
      target.innerHTML=`<p class="helper activity-status" role="status"></p><p class="helper activity-accounting"></p>
        <label>Search this request’s tool inputs and outputs</label><input id="sessionSearch${index}" oninput="renderSessionActivity(${index})" placeholder="Search tool activity"><div id="sessionSteps${index}"></div>
        <details class="activity-raw" ontoggle="openSessionRaw(this,${index})"><summary>Advanced · raw request trace</summary><div></div></details>`;
      node.dataset.loaded='true';
    }
    const events=data.events||[],accounting=events.some(e=>e.kind==='worker/traceStarted'&&e.payload?.token_accounting==='request_iterations');
    const js=events.some(e=>e.kind==='worker/executionTraceFinished')&&!events.some(e=>e.kind==='worker/executionTraceFailure');
    target.querySelector('.activity-status').textContent=retry?'Request running · activity refreshes automatically.':'Request '+data.turn.status+'.';
    target.querySelector('.activity-accounting').textContent=`${fmt(data.turn.total_tokens)} tokens · ${fmt(data.turn.cached_input_tokens)} cached${accounting?'':' · Legacy totals may include only the last iteration'}. ${js?'JavaScript capture available.':'JavaScript capture in progress or unavailable.'}`;
    const request=node.closest('.session-request');
    request.querySelector('.request-heading>.pill').textContent=data.turn.status;
    request.querySelector('.request-heading>.pill').classList.toggle('warn',data.turn.status==='failed');
    request.querySelector('.request-answer').innerHTML=assistantResponse(data.turn);
    request.querySelector('.request-metrics').textContent=`${data.turn.model||'—'} · ${ms(data.turn.first_response_ms)} first response · ${ms(data.turn.total_latency_ms)} total`;
    renderSessionActivity(index);
    const raw=target.querySelector('.activity-raw');delete raw.dataset.loaded;raw.querySelector('div').replaceChildren();if(raw.open)openSessionRaw(raw,index);
  }catch(e){
    if(generation!==traceLoad||!node.isConnected)return;
    const message='Activity could not refresh. This does not mean the bot request failed.';
    if(node.dataset.loaded)target.querySelector('.activity-status').textContent=message+' Retrying automatically.';
    else target.innerHTML='<p class="helper" role="status">'+message+' '+(retry?'Retrying automatically.':'Close and reopen to retry.')+'</p>';
  }finally{
    delete node.dataset.loading;
    if(retry&&generation===traceLoad&&node.isConnected&&node.open&&node.closest('.session-request')?.open&&!document.getElementById('usageTab')?.classList.contains('inactive'))node.refreshTimer=setTimeout(()=>loadSessionActivity(node,index,true),10000);
  }
}
function visibleTraceStep(r){return r.category==='actions'||r.phase==='commentary'||(r.kind==='user/message'&&r.events[0].payload.steered)||r.failed||r.events.some(e=>e.kind==='thread/compacted'||e.payload.item?.type==='contextCompaction')}
function renderSessionActivity(index){
  const context=sessionDetails[index],q=document.getElementById('sessionSearch'+index).value.toLowerCase();
  const rows=context.rows.map((r,i)=>({r,i})).filter(({r})=>visibleTraceStep(r));
  const box=document.getElementById('sessionSteps'+index),existing=new Map([...box.children].map(n=>[n.dataset.key,n])),kept=new Set();
  let previous=null;
  rows.forEach(({r,i},n)=>{
    if(q&&!JSON.stringify(r.events).toLowerCase().includes(q))return;
    const key=r.key,signature=JSON.stringify(r),old=existing.get(key);let node=old;
    if(!old||old.signature!==signature||old.rowIndex!==i||old.stepNumber!==n){
      const template=document.createElement('template');template.innerHTML=renderSimpleStep(r,i,n+1,index);node=template.content.firstElementChild;
      if(old?.open){node.open=true;openStepBody(node,i,index);const output=node.querySelector('.step-output-toggle');if(output&&old.querySelector('.step-output-toggle')?.open){output.open=true;openStepOutput(output,i,index)}}
      if(old){const positions=[...old.querySelectorAll('pre')].map(p=>[p.scrollTop,p.scrollLeft]);old.replaceWith(node);node.querySelectorAll('pre').forEach((p,j)=>{if(positions[j]){p.scrollTop=positions[j][0];p.scrollLeft=positions[j][1]}})}
      node.dataset.key=key;node.signature=signature;node.rowIndex=i;node.stepNumber=n;
    }
    if(node!== (previous?previous.nextElementSibling:box.firstElementChild))box.insertBefore(node,previous?previous.nextElementSibling:box.firstElementChild);
    previous=node;kept.add(node);
  });
  [...box.children].forEach(n=>{if(!kept.has(n))n.remove()});
  if(!kept.size)box.innerHTML='<p class="helper">'+(runningUsage(context.data.turn)?'Waiting for activity…':'No matching intermediate steps recorded.')+'</p>';
}
function openSessionRaw(node,index){if(!node.open||node.dataset.loaded)return;node.dataset.loaded='true';const pre=document.createElement('pre');pre.className='trace-value';pre.textContent=JSON.stringify(sessionDetails[index].data,null,2);node.querySelector('div').append(pre)}
async function exportSession(){
  if(!sessionData)return;const generation=traceLoad,data=sessionData,turns=[];
  try{
    for(const t of data.turns){turns.push(await api('/access/api/usage/turns/'+encodeURIComponent(t.audit_turn_id)));if(generation!==traceLoad)return}
    downloadTrace({...data,turns},'customer360-session-'+data.anchor_turn_id);
  }catch(e){if(generation===traceLoad)error(e)}
}
const traceTime=v=>v?new Date(v).toLocaleTimeString([], {hour12:false}):'—';
function traceCategory(kind,item){
  if(kind==='runtime/execution')return 'actions';
  if(kind.startsWith('user/')||['agentMessage','userMessage'].includes(item.type))return 'messages';
  if(kind.startsWith('api/')||kind.includes('tool')||kind.includes('Tool')||['commandExecution','fileChange','mcpToolCall','dynamicToolCall','webSearch','imageView','collabToolCall'].includes(item.type))return 'actions';
  return 'system';
}
function makeTraceRows(data){
  const rows=[],groups=new Map();
  function add(kind,payload,time,key){
    const item=payload.item||{};
    let row=key&&groups.get(key);
    if(!row){row={key:key||kind+':'+time+':'+rows.length,kind,title:item.command||item.tool||payload.tool||payload.tool_name||item.type||kind,time,category:traceCategory(kind,item),events:[],failed:false};rows.push(row);if(key)groups.set(key,row)}
    row.events.push({kind,time,payload});
    if(item.command||item.tool)row.title=item.command||item.tool;
    if(item.text)row.preview=item.text;
    if(item.phase)row.phase=item.phase;
    const status=item.status||payload.status||payload.turn?.status;
    if(status&&(kind!=='api/result'||!row.status))row.status=status;
    if(kind==='worker/toolResultForwarded')row.status='Forwarded to app-server';
    if(kind==='api/result')row.api=true;
    if(/failed|failure/i.test(kind)||status==='failed'||payload.success===false||item.success===false||payload.response?.success===false||payload.error||item.error||(item.exitCode!=null&&item.exitCode!==0))row.failed=true;
    row.search=null;
  }
  for(const m of data.messages||[])add('user/message',{text:m.message_text,steered:m.is_steered},m.created_at,null);
  for(const e of data.events||[]){
    const p=e.payload||{},item=p.item||{},id=p.callId||p.itemId||item.call_id||item.id;
    add(e.kind,p,p.recorded_at||e.occurred_at,id?(e.kind==='runtime/execution'?'execution:':'item:')+id:null);
  }
  for(const t of data.tools||[])add('api/result',t,t.completed_at||t.started_at,'item:'+t.tool_call_id);
  for(const row of rows)row.events.sort((a,b)=>new Date(a.time)-new Date(b.time));
  rows.sort((a,b)=>new Date(a.time)-new Date(b.time));
  return rows;
}
async function usageDetail(id){
  const generation=++traceLoad;
  const box=document.getElementById('adminContent');
  box.innerHTML='<div class="card">Loading session trace…</div><div id="message" role="alert"></div>';
  try{
    const data=await api('/access/api/usage/turns/'+encodeURIComponent(id));
    if(generation!==traceLoad||!document.getElementById('usageTab')||document.getElementById('usageTab').classList.contains('inactive'))return;
    traceData=data;traceRows=makeTraceRows(data);const t=data.turn,events=data.events||[];
    const started=events.some(e=>e.kind==='worker/traceStarted'),finished=events.some(e=>e.kind==='worker/traceFinished');
    const executionStarted=events.some(e=>e.kind==='worker/executionTraceStarted'),executionFinished=events.some(e=>e.kind==='worker/executionTraceFinished');
    const executionFailed=events.some(e=>['worker/executionTraceFailure','worker/executionTraceUnavailable'].includes(e.kind));
    const completeTokenAccounting=events.some(e=>e.kind==='worker/traceStarted'&&e.payload?.token_accounting==='request_iterations');
    const coverage=!started?'Legacy / unavailable runtime trace':executionFailed?'Execution capture incomplete':!finished?'Trace in progress':!executionStarted?'API/native events only · JavaScript not captured':!executionFinished?'Execution capture incomplete':'Runtime + JavaScript capture ended';
    box.innerHTML=`<div class="trace-nav"><button class="secondary" onclick="adminUsage()">← All requests</button><button class="secondary" onclick="refreshTrace()">Refresh</button><button onclick="exportTrace()">Export trace index JSON</button><span>Full API responses: open a step and download its evidence.</span></div>
      <div class="card"><div class="turn-head"><div><span class="pill">SESSION DEBUGGER</span><h2>${esc(t.display_name||t.staff_id)}</h2></div><span class="pill ${t.status==='failed'?'warn':'ok'}">${esc(t.status)}</span></div>
      <div class="facts"><div class="fact"><small>Role / channel</small>${esc(t.role||'—')} · ${esc(t.conversation_type)}</div><div class="fact"><small>Latency</small>${ms(t.first_response_ms)} first response · ${ms(t.total_latency_ms)} total</div><div class="fact"><small>Model / tokens</small>${esc(t.model||'—')} · ${fmt(t.total_tokens)} total · ${fmt(t.cached_input_tokens)} cached</div><div class="fact"><small>Trace coverage</small>${esc(coverage)} · ${fmt(events.length)} events</div></div>
      ${!started?'<p class="error">This turn has no new runtime trace. Older missing actions and outputs cannot be reconstructed.</p>':''}
      ${!completeTokenAccounting?'<p class="helper">Legacy token accounting: this request may show only its last model iteration, not the full request total.</p>':''}
      <label>Requests in this Codex session</label><select id="traceSession" onchange="usageDetail(this.value)">${(data.session_turns?.length?data.session_turns:[t]).map((s,i)=>`<option value="${esc(s.audit_turn_id)}" ${s.audit_turn_id===id?'selected':''}>${i+1}. ${esc(new Date(s.received_at).toLocaleString())} · ${esc(s.status)}</option>`).join('')}</select></div>
      <div class="card"><h2>1. User input</h2>${(data.messages||[]).filter(m=>!m.is_steered).map(m=>`<pre class="trace-prose" dir="auto">${esc(m.message_text)}</pre>`).join('')||'<p>No input recorded.</p>'}</div>
      <div class="card"><h2>2. Iterations & tool calls</h2><div class="toolbar"><div><label for="traceSearch">Search inputs and outputs</label><input id="traceSearch" placeholder="Search this request" oninput="renderTraceRows()"></div><div><label for="traceFilter">Show</label><select id="traceFilter" onchange="renderTraceRows()"><option value="all">All steps</option><option value="actions">Tool calls only</option><option value="errors">Errors only</option></select></div><button class="secondary" onclick="collapseTrace()">Collapse outputs</button></div><p class="helper" id="traceCount"></p><div id="traceTimeline"></div></div>
      <div class="card"><h2>3. Final answer</h2><div class="markdown-body" dir="auto">${assistantResponse(t)}</div></div>
      <details class="card" ontoggle="openRawTrace(this)"><summary>Advanced debugging · raw events & runtime configuration</summary><p class="helper">Original protocol records, including lifecycle duplicates and IDs. API returned and worker forwarding are recorded separately; forwarding does not prove model consumption. Credentials are redacted. No hidden reasoning is included.</p><div class="raw-trace"></div></details><div id="message" role="alert"></div>`;
    renderTraceRows();
  }catch(e){if(generation===traceLoad)box.innerHTML=`<button onclick="adminUsage()">Back to usage</button><div class="error" role="alert">${esc(e.message)}</div>`}
}
function refreshTrace(){if(traceData)usageDetail(traceData.turn.audit_turn_id)}
function renderTraceRows(){
  const q=document.getElementById('traceSearch').value.toLowerCase(),filter=document.getElementById('traceFilter').value;
  const steps=traceRows.map((r,i)=>({r,i})).filter(({r})=>r.category==='actions'||r.phase==='commentary'||(r.kind==='user/message'&&r.events[0].payload.steered)||r.failed||r.events.some(e=>e.payload.item?.type==='contextCompaction'||e.kind==='thread/compacted'));
  const selected=steps.filter(({r})=>{
    if(filter==='errors'?!r.failed:filter!=='all'&&r.category!==filter)return false;
    if(q){r.search??=JSON.stringify(r.events).toLowerCase();if(!r.search.includes(q)&&!r.title.toLowerCase().includes(q))return false}return true;
  });
  document.getElementById('traceCount').textContent=selected.length+' of '+steps.length+' steps';
  document.getElementById('traceTimeline').innerHTML=selected.length?selected.map(({r,i})=>renderSimpleStep(r,i,steps.findIndex(s=>s.i===i)+1)).join(''):'<div class="empty">'+(steps.length?'No matching steps.':'No intermediate steps were recorded.')+'</div>';
}
function stepContent(row){
  const last=kind=>row.events.filter(e=>e.kind===kind).at(-1)?.payload;
  if(row.kind==='runtime/execution'){
    const items=row.events.map(e=>e.payload.item||{}),call=items.find(i=>i.type==='custom_tool_call'),result=items.filter(i=>i.type==='custom_tool_call_output').at(-1);
    const raw=result?.output;
    const output=Array.isArray(raw)?raw.map(c=>c.text??c).map(readable).join('\n'):raw;
    return {input:call?.input,output,source:'Codex-recorded execution output',status:result?'Completed':'In progress / incomplete',title:call?.name==='exec'?'JavaScript execution':call?.name==='wait'?'Execution continuation':call?.name||'Execution result'};
  }
  const item=(last('item/completed')||last('item/started'))?.item||{};
  const apiResult=last('api/result'),requested=last('worker/toolRequested')||last('item/tool/call');
  const response=last('worker/toolResultPrepared')?.response;
  let input=requested?.arguments??item.arguments??apiResult?.arguments??item.command;
  let output,source;
  const content=response?.contentItems??item.contentItems;
  if(content){output=content.map(c=>{if(c.text==null)return c;try{return JSON.parse(c.text)}catch(e){return c.text}});if(output.length===1)output=output[0];source='Tool output'}
  else if(item.aggregatedOutput!=null){output=item.aggregatedOutput;source='Command output'}
  else if(apiResult?.response_payload!=null){output=apiResult.response_payload;source='API output'}
  else if(apiResult?.response_bytes!=null){output={bytes:apiResult.response_bytes,note:'Full API response copies are not retained in Audit. Operation metadata, workspace files and run reports are separate.'};source='API operation metadata'}
  else if(item.result!=null){output=item.result;source='Tool output'}
  else if(item.changes){output=item.changes;source='File changes'}
  else {const chunks=row.events.filter(e=>e.kind.endsWith('/outputDelta'));if(chunks.length){output=chunks.map(e=>e.payload.delta||'').join('');source='Partial output'}}
  const failure=last('worker/toolDeliveryFailed');
  const error=failure?.error||item.error||apiResult?.error_text||row.events.find(e=>e.payload.error)?.payload.error;
  const status=row.failed?'Failed':last('worker/toolResultForwarded')?'Completed':item.status==='completed'||apiResult?.status==='completed'?'Completed':'In progress / incomplete';
  return {input,output,source,error,status,evidenceUrl:null,duration:item.durationMs??apiResult?.duration_ms,title:item.tool||apiResult?.tool_name||(item.type==='commandExecution'?'Shell command':row.title)};
}
const readable=v=>typeof v==='string'?v:JSON.stringify(v,null,2);
function renderSimpleStep(row,index,number,sessionIndex=null){
  if(row.phase==='commentary')return `<div class="trace-entry"><div class="helper">${number}. Assistant update · ${esc(traceTime(row.time))}</div><pre class="trace-prose" dir="auto">${esc(row.preview||row.events.filter(e=>e.kind==='item/agentMessage/delta').map(e=>e.payload.delta||'').join(''))}</pre></div>`;
  if(row.kind==='user/message')return `<div class="trace-entry"><strong>${number}. User follow-up · ${esc(traceTime(row.time))}</strong><pre class="trace-prose" dir="auto">${esc(row.events[0].payload.text)}</pre></div>`;
  if(row.events.some(e=>e.payload.item?.type==='contextCompaction'||e.kind==='thread/compacted'))return `<div class="trace-entry"><span class="helper">${number}. Conversation context compacted</span></div>`;
  const s=stepContent(row);
  return `<details class="trace-entry trace-tool ${row.failed?'trace-failed':''}" ontoggle="openStepBody(this,${index},${sessionIndex})"><summary><strong>${number}. ${esc(s.title)}</strong><span class="pill ${row.failed?'warn':''}">${esc(s.status)}</span><span class="helper">${esc(traceTime(row.time))}${s.duration!=null?' · '+ms(s.duration):''}</span></summary><div class="step-body"></div></details>`;
}
function openStepBody(node,index,sessionIndex=null){
  if(!node.open||node.dataset.loaded)return;node.dataset.loaded='true';
  const row=(sessionIndex===null?traceRows:sessionDetails[sessionIndex].rows)[index],s=stepContent(row);
  if(s.evidenceUrl){const link=document.createElement('a');link.href=s.evidenceUrl;link.textContent='Download complete preserved API evidence';link.setAttribute('download','');node.appendChild(link)}
  node.querySelector('.step-body').innerHTML=`${s.input!==undefined?`<label class="tool-label">Input</label><pre class="trace-value">${esc(readable(s.input))}</pre>`:''}${s.error?`<pre class="error">${esc(readable(s.error))}</pre>`:''}${s.output!==undefined?`<details class="step-output-toggle" ontoggle="openStepOutput(this,${index},${sessionIndex})"><summary>Output</summary><div class="step-output"></div></details>`:'<p class="helper">No output recorded yet.</p>'}`;
}
function decodeOutputJson(value,depth=0){
  if(depth>=20)return value;
  if(typeof value==='string'){
    const text=value.trim();
    if(!text.startsWith('{')&&!text.startsWith('['))return value;
    try{return decodeOutputJson(JSON.parse(text),depth+1)}catch{return value}
  }
  if(Array.isArray(value))return value.map(item=>decodeOutputJson(item,depth+1));
  if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).map(([key,item])=>[key,decodeOutputJson(item,depth+1)]));
  return value;
}
function openStepOutput(node,index,sessionIndex=null){
  if(!node.open||node.dataset.loaded)return;node.dataset.loaded='true';
  const output=stepContent((sessionIndex===null?traceRows:sessionDetails[sessionIndex].rows)[index]).output;
  const original=readable(output),formatted=readable(decodeOutputJson(output));
  const container=node.querySelector('.step-output'),pre=document.createElement('pre');
  pre.className='trace-value';pre.textContent=formatted;
  if(formatted!==original){
    const label=document.createElement('p');label.className='helper';label.textContent='Formatted view — JSON text decoded for readability. The recorded tool response is unchanged.';container.append(label);
  }
  container.append(pre);
  if(formatted!==original){
    const raw=document.createElement('details'),summary=document.createElement('summary');summary.textContent='Raw output';raw.append(summary);
    raw.addEventListener('toggle',()=>{if(!raw.open||raw.dataset.loaded)return;raw.dataset.loaded='true';const value=document.createElement('pre');value.className='trace-value';value.textContent=original;raw.append(value)});
    container.append(raw);
  }
}
function openRawTrace(node){if(!node.open||node.dataset.loaded)return;node.dataset.loaded='true';const pre=document.createElement('pre');pre.className='trace-value';pre.textContent=JSON.stringify(traceData,null,2);node.querySelector('.raw-trace').append(pre)}
function collapseTrace(){document.querySelectorAll('#traceTimeline details[open]').forEach(x=>x.open=false)}
function exportTrace(){if(traceData)downloadTrace(traceData,'customer360-'+traceData.turn.audit_turn_id)}
function downloadTrace(data,name){const blob=new Blob([JSON.stringify(data,null,2)],{type:'application/json'});const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name.replace(/[^a-z0-9_-]/gi,'_')+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}
"""

USAGE_CSS = """
    .admin-page{margin:0!important;border-top:4px solid #f4c400!important;box-shadow:none!important;min-height:100vh;background:#f4f7fb!important}
    .admin-page>header{display:flex;align-items:center;gap:34px;padding:0 28px;height:76px;background:white}
    .portal-brand{display:flex;align-items:center;gap:14px;white-space:nowrap;font-size:18px;font-weight:750}.portal-brand b{background:#f4c400;padding:4px 9px;color:#17334b}.portal-brand span{border-left:1px solid #dce7ef;padding-left:14px}
    .admin-page .admin-nav{display:flex;align-self:stretch;align-items:stretch;gap:24px;margin:0;flex-wrap:nowrap}.admin-page .admin-nav button{background:transparent;color:#0877cf;border:0;border-bottom:3px solid #0877cf;border-radius:0;margin:0;padding:0 2px;font-size:14px;font-weight:600;white-space:nowrap}.admin-page .admin-nav button.inactive{color:#607689;border-bottom-color:transparent}
    .admin-page header .topline{margin-left:auto;font-size:12px;max-width:260px}.admin-page header .topline strong{display:block;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .admin-page main{width:100%!important;margin:0!important;padding:24px 28px}.admin-page .card{background:white}
    .usage-heading{display:flex;gap:28px;align-items:end;justify-content:space-between;margin-bottom:20px}.usage-heading h2{white-space:nowrap}.usage-heading .toolbar{max-width:800px;flex:1}.usage-heading label{margin-top:0}
    .admin-page .stats{gap:10px}.admin-page .stat{padding:10px 14px;background:white;border:1px solid #e1e8f0;display:flex;align-items:center;gap:12px}.admin-page .stat strong{order:-1;font-size:21px;margin:0}.admin-page .stat small{font-size:12px}
    .admin-page pre.trace-prose{font:14px/1.65 Inter,system-ui,sans-serif;background:white;padding:8px 0}
    @media(max-width:1050px){.admin-page>header{height:auto;min-height:76px;gap:18px;flex-wrap:wrap;padding:14px 20px}.admin-page header .topline{display:none}.admin-page .admin-nav{min-height:42px}.usage-heading{display:block}.usage-heading .toolbar{max-width:none}}
    @media(max-width:640px){.admin-page main{padding:16px}.admin-page>header{gap:8px}.admin-page .admin-nav{gap:14px;overflow:auto;width:100%}.admin-page .admin-nav button{font-size:12px}.admin-page .stat{flex-direction:column;align-items:start;gap:4px}}

    main{width:calc(100% - 64px);max-width:none!important;margin:32px auto}
    .usage-layout{display:grid;grid-template-columns:350px minmax(0,1fr);gap:24px;align-items:start}
    #usageTurns{min-width:0;max-height:calc(100vh - 100px);overflow:auto;position:sticky;top:16px}
    #usageConversation{min-width:0}.usage-layout.focus-session{grid-template-columns:1fr}.focus-session #usageTurns{display:none}
    .session-list-item{padding:16px;border:1px solid #dbe7ee;background:white;border-radius:10px;margin-bottom:8px;cursor:pointer}
    .session-list-item:hover,.session-list-item:focus,.session-list-item.selected{border-color:#0877cf;background:#f2f9ff;outline:2px solid transparent}
    .session-list-item .turn-head{gap:6px;align-items:start;flex-wrap:wrap}.session-list-item .pill{font-size:10px;padding:3px 7px}
    .session-preview{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere;margin:9px 0;font-size:14px}
    .conversation-heading{padding:20px 0}.conversation-heading h2{margin:8px 0}.conversation-heading p{margin:0}
    .session-request{border:1px solid #cadfec;border-radius:12px;margin-bottom:28px;overflow:hidden;background:white}
    .request-heading{display:flex;gap:12px;align-items:center;background:#eaf4ff;border-bottom:1px solid #c6def3;padding:18px 22px}
    .request-heading{cursor:pointer;list-style:none}.request-heading::-webkit-details-marker{display:none}.request-heading:before{content:'▸'}.session-request[open]>.request-heading:before{content:'▾'}.request-heading>div{min-width:0}.request-heading .session-preview{margin:5px 0 0}
    .markdown-body{font:14px/1.65 Inter,system-ui,sans-serif;overflow-wrap:anywhere;min-width:0}.markdown-body table{display:block;max-width:100%;overflow:auto;border-collapse:collapse;margin:14px 0}.markdown-body th,.markdown-body td{padding:8px 12px;border:1px solid #dce7ef;text-align:start;vertical-align:top}.markdown-body th{background:#f0f6fb}.markdown-body pre{overflow:auto;padding:12px;background:#f4f7fb;white-space:pre}.markdown-body code{font-family:monospace}.markdown-body blockquote{border-inline-start:3px solid #b3cce0;margin-inline:0;padding-inline:16px;color:#53687a}.markdown-body h1,.markdown-body h2,.markdown-body h3{margin:18px 0 8px}
    .request-heading time{display:block;font-size:12px;color:#59758d;margin-top:4px}.request-heading>.pill{margin-left:auto}
    .request-number{display:grid;place-items:center;width:34px;height:34px;background:#0877cf;color:white;border-radius:9px;font-weight:700;flex-shrink:0}
    .request-content{padding:6px 22px 22px}.request-content h4{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:#607689}
    .session-activity>summary{display:flex;align-items:center;gap:8px;font-weight:600}.session-activity>summary:before{content:'▸'}.session-activity[open]>summary:before{content:'▾'}
    .trace-entry{background:#f7f9fb;border:1px solid #e0e7ed!important;border-radius:8px}.trace-entry .pill{padding:3px 8px;border-radius:5px}
    .trace-tool>summary{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.trace-tool>summary:before{content:'▸'}.trace-tool[open]>summary:before{content:'▾'}.trace-tool>summary>.helper{margin-left:auto}
    .trace-entry .step-output-toggle>summary{display:list-item}.tool-label{font-size:12px;font-weight:600}
    @media(max-width:1000px){main{width:calc(100% - 32px)}.usage-layout{grid-template-columns:1fr}#usageTurns{position:static;max-height:none}.usage-layout.has-conversation #usageTurns{display:none}}

    .session-activity{border-top:1px solid #dce7ef;border-bottom:1px solid #dce7ef;padding:12px 0;margin:14px 0}
    .session-activity summary{cursor:pointer;overflow-wrap:anywhere}
    .trace-nav{display:flex;flex-wrap:wrap;gap:8px}.trace-nav button.secondary{margin-left:0}
    .trace-value{direction:ltr;text-align:left;white-space:pre-wrap;overflow-wrap:anywhere;max-height:600px;overflow:auto;font-size:13px}
    .trace-id{overflow-wrap:anywhere}.trace-entry{border-left:3px solid #9fcce9;border-bottom:1px solid #e2edf4;padding:14px;margin:8px 0}
    .trace-entry summary{cursor:pointer;overflow-wrap:anywhere;line-height:1.6}.trace-entry summary:hover{color:#0877cf}
    .trace-failed{border-left-color:#ce3a52}.trace-body{padding:12px 0 0 12px}.trace-body details{margin:8px 0 8px 10px}
    .trace-body pre{direction:ltr;text-align:left;white-space:pre-wrap;overflow-wrap:anywhere;max-height:440px;overflow:auto;font-size:13px}
    pre.trace-prose{white-space:pre-wrap;overflow-wrap:anywhere;text-align:start;max-height:none}
"""
