"""Task run logs, historical results and destination/access administration."""

AUTOMATION_CSS = r"""
.automation-page{width:100%;max-width:1440px;margin:0 auto;box-sizing:border-box}
.auto-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:20px 0}
.auto-metric{padding:16px;border-radius:10px;background:#f1f7fc;overflow-wrap:anywhere}
.auto-metric strong{display:block;font-size:25px;margin-top:6px}.auto-metric span{font-size:13px;color:#52728f}
.auto-progress{width:100%;height:12px;accent-color:#0877cf;margin:8px 0}
.auto-progress::-webkit-progress-bar{background:#e7f0f7;border-radius:6px}.auto-progress::-webkit-progress-value{background:#0877cf;border-radius:6px}.auto-progress::-moz-progress-bar{background:#0877cf;border-radius:6px}
.auto-info{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px 24px}
.auto-info p{margin:4px 0;overflow-wrap:anywhere}.auto-history-row{padding:12px 0;border-bottom:1px solid #e2ecf4;display:flex;justify-content:space-between;gap:16px;align-items:center}
.auto-overview-actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:20px}.auto-overview-actions button{margin:0}
@media(max-width:700px){.auto-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.auto-info{grid-template-columns:1fr}}
.automation-page .card{background:#fff}
.automation-page h3{margin:0 0 12px}
.automation-page button.secondary{margin-left:0}
.automation-page .topline{flex-wrap:wrap}
.automation-page .topline button{margin-top:0}
.auto-back{margin:0 0 16px!important}
.auto-actions,.auto-list-footer{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.auto-list-footer{justify-content:space-between}
.auto-list-footer button{margin-top:0}
.auto-actions button{margin:12px 0 0}
.auto-details summary{cursor:pointer;font-weight:600;color:#174768}
.auto-details{margin-top:16px}
.auto-details .checklist{margin-top:12px}
.auto-check,.automation-page .auto-check{display:flex;align-items:center;gap:9px;margin:10px 0;color:#173f60;cursor:pointer}
.automation-page input[type=checkbox]{width:18px;height:18px;flex:0 0 18px;margin:0;padding:0;accent-color:#0877cf}
.auto-note,.auto-plan{background:#f1f7fc;border-radius:8px;padding:14px;margin:18px 0 0}
.auto-prose{white-space:pre-wrap;overflow-wrap:anywhere}
.auto-permissions{max-height:480px;overflow:auto;margin-top:12px}
.auto-permission{display:flex;align-items:center;justify-content:space-between;gap:16px;margin:0;padding:13px 4px;border-bottom:1px solid #edf2f6;color:#173f60;cursor:pointer}
.auto-permission>span:first-child{min-width:0;overflow-wrap:anywhere}
.auto-permission small{display:block;margin-top:3px;color:#607d98}
.auto-permission-control{display:flex;align-items:center;gap:12px;flex-shrink:0}
.auto-permission-control>span{font-size:12px;color:#607d98}
.auto-group-row{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:14px 0;border-bottom:1px solid #edf2f6}
.auto-group-row>div{min-width:0;overflow-wrap:anywhere}.auto-group-row button{margin:0}
.automation-page .sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.automation-page .hidden{display:none}
"""

AUTOMATION_SCRIPT = r"""
let automationMe=null,automationRows=[],automationGroups=[],automationTimer=null,automationEditor=0;
let automationPermissionPeople=[],selectedReportGroup=null;
const autoDays=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
function automationAllowed(){return (automationMe?.permissions||[]).includes('automations.manage')}
function automationNav(me){automationMe=me;return `<button id="automationsTab" class="inactive" onclick="showAutomations()">Automations</button>`}
function automationStatus(a){return a.definition.selection!=null?'Historical':a.definition.trigger==='manual'?'Manual':a.enabled?'Active':'Paused'}
function automationHeartbeatTime(value){const s=String(value||'');return new Date(/[zZ]$|[+-]\d{2}:\d{2}$/.test(s)?s:s+'Z').getTime()}
function autoDate(value,zone='UTC'){return value?new Intl.DateTimeFormat('en-GB',{timeZone:zone,dateStyle:'medium',timeStyle:'short'}).format(new Date(automationHeartbeatTime(value)))+' · '+zone:'—'}
async function showAutomations(){automationEditor++;window.automationRunView=null;
 if(!activateTab('automations'))return;clearTimeout(automationTimer);
 try{const inspect=automationAllowed()||(automationMe?.permissions||[]).includes('access.manage');const [data,groups,workers]=await Promise.all([api('/access/api/automations'),inspect?api('/access/api/groups'):Promise.resolve({groups:[]}),inspect?api('/access/api/automation-workers'):Promise.resolve({workers:[]})]);
 automationRows=data.automations;automationGroups=groups.groups;
 const connected=workers.workers.filter(w=>Date.now()-automationHeartbeatTime(w.heartbeat_at)<120000),active=connected.reduce((n,w)=>n+Number(w.metrics.active||0),0),capacity=connected.reduce((n,w)=>n+Number(w.metrics.slots||0),0);
 document.getElementById('adminContent').innerHTML=`<div class="automation-page"><div class="card"><div class="topline"><div><h2>Automations</h2><p class="muted">Create and adjust tasks in your Customer360 chat. Follow their runs here.</p></div></div>
 <div class="auto-list-footer"><span class="helper">${capacity?`${active} of ${capacity} analysis slots in use`:inspect?'No automation worker connected':'Your task runs and results'}</span>
 ${(automationMe.permissions||[]).includes('access.manage')?'<button class="secondary" onclick="showAutomationAccess()">Manage access</button>':''}</div>
 ${connected.length?`<details class="auto-details"><summary>Worker details</summary><p>${connected.map((w,i)=>`<span class="pill ${automationRows.some(a=>Number(w.metrics.memory_percent)>=a.definition.memory_warning_percent)?'warn':''}">Worker ${i+1} · ${fmt(w.metrics.active)} / ${fmt(w.metrics.slots)} jobs · memory ${Number(w.metrics.memory_percent).toFixed(0)}%</span>`).join(' ')}</p></details>`:''}</div>
 <div id="message"></div><div id="automationList">${automationRows.map(a=>`<div class="card"><div class="topline"><h3>${esc(a.name)}</h3><span class="pill ${a.enabled?'ok':''}">${automationStatus(a)}</span></div>
 <p class="auto-review-excerpt">${esc((a.definition.selection_preview?.summary||a.definition.selection_description||a.definition.instructions).slice(0,260))}${(a.definition.selection_preview?.summary||a.definition.selection_description||a.definition.instructions).length>260?'…':''}</p><p class="helper">${esc(automationScheduleLabel(a.definition))}</p>
 <div class="auto-actions">
 <button onclick="showAutomationRuns('${esc(a.automation_id)}')">Overview & results</button></div></div>`).join('')||'<div class="card empty"><h3>Your first automation starts with instructions</h3><p>Codex can find the right customers and calls, analyze them and prepare reports.</p></div>'}</div></div>`;
 }catch(e){error(e)}
}
function automationText(d){
 if(!d.selection)return d.instructions;
 return [...new Set([d.selection_description||d.selection_preview?.summary||'',d.instructions||'',d.output_instructions||''].filter(Boolean))].join('\n\n');
}
function readAutomationSchedule(d){
 const result={timing:d.trigger==='cron'?'custom':d.trigger,time:'09:00',days:['1'],day:'1',cron:d.cron||''};
 if(d.trigger!=='cron')return result;
 const p=(d.cron||'').trim().split(/\s+/);
 if(p.length!==5||!/^\d+$/.test(p[0])||!/^\d+$/.test(p[1])||Number(p[0])>59||Number(p[1])>23||p[3]!=='*')return result;
 result.time=p[1].padStart(2,'0')+':'+p[0].padStart(2,'0');
 if(p[2]==='*'&&p[4]==='*')result.timing='daily';
 else if(p[2]==='*'&&p[4]==='1-5')result.timing='weekdays';
 else if(p[2]==='*'&&/^[0-6](,[0-6])*$/.test(p[4])){result.timing='weekly';result.days=p[4].split(',')}
 else if(/^\d+$/.test(p[2])&&Number(p[2])>=1&&Number(p[2])<=31&&p[4]==='*'){result.timing='monthly';result.day=p[2]}
 return result;
}
function automationScheduleLabel(d){
 const s=readAutomationSchedule(d),zone=d.timezone||'UTC';
 const descriptions={manual:'Run when you choose',data_update:d.data_update_source==='call_transcripts'?'After new or changed call transcripts are published':'After each successful data update',daily:`Every day at ${s.time}`,weekdays:`Monday–Friday at ${s.time}`,weekly:`Every ${s.days.map(n=>autoDays[Number(n)]).join(', ')} at ${s.time}`,monthly:`Day ${s.day} of each month at ${s.time}`,custom:`Custom schedule: ${s.cron}`};
 return descriptions[s.timing]+(!['manual','data_update'].includes(s.timing)?` · ${zone}`:'');
}
function autoGroupLabel(g){
 const duplicate=automationGroups.filter(x=>x.display_name===g.display_name).length>1;
 return g.display_name+(duplicate?' · '+g.conversation_id.slice(-8):'');
}
async function loadAutomationChanges(box,id,before=0){
 if(!box.open||box.dataset.loading==='true'||(!before&&box.dataset.loaded==='true'))return;
 box.dataset.loading='true';const list=box.querySelector('.auto-change-list');
 try{const data=await api('/access/api/automations/'+id+'/changes?before='+before);
 if(!box.isConnected)return;list.querySelector('button')?.remove();
 list.insertAdjacentHTML('beforeend',data.changes.map(e=>{const old=e.details.before,after=e.details.definition||{};
 const fields=Object.keys(after).filter(k=>!old||JSON.stringify(old[k])!==JSON.stringify(after[k]));
 return `<details><summary>${esc(e.actor_name)} · ${esc(autoDate(e.created_at))}</summary>${!old?'<p class="helper">Earlier values were not recorded for this save.</p>':''}${fields.map(k=>`<strong>${esc(k.replaceAll('_',' '))}</strong>${old?`<p>Before</p><pre>${esc(typeof old[k]==='string'?old[k]:JSON.stringify(old[k],null,2)??'—')}</pre>`:''}<p>After</p><pre>${esc(typeof after[k]==='string'?after[k]:JSON.stringify(after[k],null,2))}</pre>`).join('')}</details>`}).join('')||'<p>No changes recorded.</p>');
 if(data.next_cursor)list.insertAdjacentHTML('beforeend',`<button class="secondary" onclick="loadAutomationChanges(this.closest('.auto-details'),'${id}',${data.next_cursor})">Older changes</button>`);
 box.dataset.loaded='true';
 }catch(e){list.textContent=e.message}finally{box.dataset.loading='false'}
}
function automationOverviewHTML(r,id){
 if(r.task){const summary=r.summary||{};return `<div class="topline"><h2>${esc(r.name)}</h2><span class="pill">${esc(r.paused?'Paused':r.status.replaceAll('_',' '))}</span></div>
 <p class="helper">${esc(autoDate(r.created_at,r.timezone))}</p><div class="auto-metrics"><div class="auto-metric"><span>Saved findings</span><strong>${fmt(summary.findings||0)}</strong></div><div class="auto-metric"><span>Customers with findings</span><strong>${fmt(summary.records||0)}</strong></div></div>
 <p>${r.status==='awaiting_go'?'Scope preview ready. Discuss and approve it in your private Customer360 chat.':r.status==='report_ready'&&r.delivery==='review'?'Results are saved. Review and approve delivery in your private Customer360 chat.':'Codex manages this analysis as one task session.'}</p>
 <p><strong>Report destination</strong><br>${(r.report_destinations||[]).map(esc).join(', ')} · ${r.delivery==='review'?'Review before sending':'Automatic delivery'}</p>
 ${(r.notifications||[]).some(n=>['failed','uncertain'].includes(n.status))?'<p class="error">A completion message could not be confirmed. Results remain saved; ask Customer360 to inspect this run. No blind resend was attempted.</p>':''}
 <button class="secondary" onclick="showAutomationQueue('${r.run_id}','${id}')">Run details</button>`}

 const analysis=r.counts.filter(x=>x.phase==='analyze'),count=states=>analysis.filter(x=>states.includes(x.status)).reduce((n,x)=>n+Number(x.count),0);
 const done=count(['completed']),total=analysis.reduce((n,x)=>n+Number(x.count),0),active=count(['running']),attention=count(['failed','uncertain','interrupted']),summary=r.summary||{};
 const elapsed=r.started_at?Math.max(1,((r.completed_at?new Date(r.completed_at):new Date())-new Date(r.started_at))/1000):0;
 const live=false,needsReview=false;
 return `<div class="topline"><div><h2>${esc(r.name)}</h2><p class="helper">${esc(autoDate(r.created_at,r.timezone))}</p></div><span class="pill ${live?'':'ok'}">${esc(r.paused?'Paused':r.status.replaceAll('_',' '))}</span></div>
 <div class="auto-metrics"><div class="auto-metric"><span>${esc(r.unit)} completed</span><strong>${fmt(done)} / ${fmt(total)}</strong></div><div class="auto-metric"><span>Analyzing now</span><strong>${fmt(active)}</strong></div><div class="auto-metric"><span>Need attention</span><strong>${fmt(attention)}</strong></div><div class="auto-metric"><span>${esc(r.unit)} / minute</span><strong>${elapsed?(done/elapsed*60).toFixed(1):'—'}</strong></div></div>
 <progress class="auto-progress" aria-label="Analysis progress" value="${done}" max="${total||1}"></progress>
 ${r.counts.some(x=>x.phase==='select'&&['pending','running'].includes(x.status))?'<p class="helper">Selecting cases; totals are not final yet.</p>':''}
 <div class="auto-info"><p><strong>Coverage</strong><br>${fmt(summary.records||0)} customers${summary.duration_seconds!=null?' · '+(Number(summary.duration_seconds)/3600).toFixed(1)+' call hours':''}${summary.regions?'<br>'+esc(summary.regions):''}</p>
 <p><strong>Report destination</strong><br>${(r.report_destinations||[]).map(esc).join(', ')}<br>${r.delivery==='review'?'Review before sending':'Automatic delivery'}</p>
 ${summary.first_call_at?`<p><strong>Call period</strong><br>${esc(autoDate(summary.first_call_at,r.timezone))}<br>to ${esc(autoDate(summary.last_call_at,r.timezone))}</p>`:''}
 <p><strong>Updated</strong><br>${esc(autoDate(new Date().toISOString(),r.timezone))}</p></div>
 ${(r.progress_cards||[]).some(c=>c.error||c.status==='uncertain')?'<p class="error">A DingTalk progress update could not be confirmed. Analysis progress above is current; delivery details are available below.</p>':''}
 <div class="auto-overview-actions"><button onclick="showAutomationReports('${r.run_id}','${id}')">${needsReview?'Review reports':'View results'}</button>
 <button class="secondary" onclick="showAutomationQueue('${r.run_id}','${id}')">Technical details</button>
</div>`;
}
async function showAutomationRuns(id,selectedRun){automationEditor++;clearTimeout(automationTimer);window.automationRunView=id;try{
 const data=await api('/access/api/automations/'+id+'/runs');if(window.automationRunView!==id)return;
 window.automationVisibleRuns=data.runs;
 const current=data.runs.find(r=>r.run_id===selectedRun)||data.runs[0];
 const a=automationRows.find(a=>a.automation_id===id),zone=a?.definition.timezone||'UTC';
 document.getElementById('adminContent').innerHTML=`<div class="automation-page"><button class="secondary auto-back" onclick="showAutomations()">← Automations</button><div id="message"></div>
 ${current?'<div class="card" id="autoRunOverview" aria-live="polite">Loading current progress…</div>':'<div class="card"><h2>'+esc(a?.name||'Automation')+'</h2><p>No runs yet. Create and manage tasks in your Customer360 chat.</p></div>'}
 ${a?`<div class="card"><strong>Schedule</strong><p>${esc(automationScheduleLabel(a.definition))}${a.definition.trigger!=='manual'&&!a.enabled?' · Paused':''}</p>${a.next_run_at?'<p>Next run: '+esc(autoDate(a.next_run_at,zone))+'</p>':''}<details class="auto-details"><summary>Instructions & requested output</summary><p class="auto-prose">${esc(automationText(a.definition))}</p></details><details class="auto-details" ontoggle="loadAutomationChanges(this,'${id}')"><summary>Definition change history</summary><div class="auto-change-list"></div></details></div>`:''}
 <details class="card auto-details" id="autoRunHistory" ${current?'':'open'}><summary>History · ${data.runs.length} runs and preparations</summary>${data.runs.map(r=>{
 const preparation=r.counts.some(c=>c.phase==='plan');return `<div class="auto-history-row"><div><strong>${preparation?'Selection preview':'Analysis run'}</strong><p class="helper">${esc(autoDate(r.created_at,r.definition.timezone))} · ${esc(r.status.replaceAll('_',' '))}</p></div><button class="secondary" onclick="showAutomationRuns('${id}','${r.run_id}')">Open</button></div>`}).join('')||'<p>No runs yet.</p>'}</details></div>`;
 if(current)await refreshAutomationOverview(id,current.run_id);
 }catch(e){error(e)}}
async function refreshAutomationOverview(id,run){if(window.automationRunView!==id)return;try{
 const r=await api('/access/api/automation-runs/'+run+'/overview');if(window.automationRunView!==id)return;
 const box=document.getElementById('autoRunOverview');if(!box)return;
 box.innerHTML=automationOverviewHTML(r,id);
 if(['pending','running'].includes(r.status))automationTimer=setTimeout(()=>refreshAutomationOverview(id,run),10000);
 }catch(e){if(window.automationRunView===id){error(e);automationTimer=setTimeout(()=>refreshAutomationOverview(id,run),10000)}}}
async function showAutomationAccess(){automationEditor++;clearTimeout(automationTimer);window.automationRunView=null;try{
 const [people,groups,options]=await Promise.all([api('/access/api/automation-permissions'),api('/access/api/groups'),api('/access/api/options')]);automationGroups=groups.groups;window.automationTeams=options.teams;automationPermissionPeople=people.people;
 document.getElementById('adminContent').innerHTML=`<div class="automation-page"><button class="secondary auto-back" onclick="showAutomations()">← Automations</button><div id="message"></div><div class="card"><h2>Automation access</h2>
 <p class="helper">Recurring schedules are for designated employees. Ordinary chat analysis and one-time tasks use normal data access.</p>
 <label class="sr-only" for="autoPermissionSearch">Search employees</label><input type="search" id="autoPermissionSearch" placeholder="Search employees…" oninput="renderAutomationPermissions()"><div id="autoPermissionPeople" class="auto-permissions"></div></div>
 <div class="card"><div class="topline"><div><h3>Group destinations</h3><p class="helper">Register each group's name and the data it may receive.</p></div><button onclick="pickReportGroup(this)">Add from DingTalk</button></div>
 <div class="auto-group-list">${groups.groups.map((g,i)=>`<div class="auto-group-row"><div><strong>${esc(autoGroupLabel(g))}</strong><p class="helper">${g.active?'Active':'Disabled'} · ${g.chat_enabled===false?'Reports only':'Chat enabled'} · ${esc(g.scopes.map(s=>s.kind==='all'?'All customers':s.value).join(', '))}</p></div><button class="secondary" onclick="editReportGroup(automationGroups[${i}].conversation_id)">Edit</button></div>`).join('')||'<p class="helper">No groups registered yet.</p>'}</div></div><div id="groupEditor"></div></div>`;
 renderAutomationPermissions();
 }catch(e){error(e)}}
function renderAutomationPermissions(){
 const q=document.getElementById('autoPermissionSearch').value.trim().toLocaleLowerCase();
 document.getElementById('autoPermissionPeople').innerHTML=automationPermissionPeople.filter(p=>p.display_name.toLocaleLowerCase().includes(q)).map(p=>`<div class="auto-permission"><span><strong>${esc(p.display_name)}</strong><small>${p.active?esc(String(p.role).replaceAll('_',' ')):'Inactive account'}</small></span><span>${[['automations.schedule','scheduling_enabled','Recurring schedules'],['automations.manage','automations_enabled','Shared workflow management']].map(([permission,key,label])=>`<label class="auto-permission-control"><span>${label}</span><input type="checkbox" aria-label="${label} for ${esc(p.display_name)}" data-id="${esc(p.principal_id)}" onchange="setAutomationPermission(this.dataset.id,this,'${permission}')" ${p[key]?'checked':''} ${!p.active?'disabled':''}></label>`).join('')}</span></div>`).join('')||'<p class="helper">No matching employees.</p>';
}
async function setAutomationPermission(id,input,permission){input.disabled=true;try{
 await api('/access/api/automation-permissions/'+encodeURIComponent(id),{method:'PUT',body:JSON.stringify({enabled:input.checked,permission})});
 automationPermissionPeople.find(p=>p.principal_id===id)[permission==='automations.schedule'?'scheduling_enabled':'automations_enabled']=input.checked;
 if(id===automationMe.principal_id)automationMe.permissions=input.checked?[...new Set([...automationMe.permissions,permission])]:automationMe.permissions.filter(p=>p!==permission);
 renderAutomationPermissions();
 }catch(e){input.checked=!input.checked;input.disabled=false;error(e)}}
async function pickReportGroup(button){if(button)button.disabled=true;try{
 const result=await openDingTalkPicker('group',{isAllowCreateGroup:false,filterNotOwnerGroup:false});
 if(!result?.openConversationId||!result?.title)throw new Error('DingTalk did not return a group name and identity.');
 editReportGroup(result.openConversationId,result.title);
 }catch(e){error(e)}finally{if(button)button.disabled=false}}
function editReportGroup(id,title){
 const saved=automationGroups.find(g=>g.conversation_id===id);selectedReportGroup=saved?{...saved,display_name:title||saved.display_name}:{conversation_id:id,display_name:title,revision:0,active:true,scopes:[]};const g=selectedReportGroup;
 document.getElementById('groupEditor').innerHTML=`<div class="card"><h3>${saved?'Edit group destination':'Add group destination'}</h3><label for="reportGroupName">Group name</label><input id="reportGroupName" value="${esc(g.display_name)}" maxlength="255"><p class="helper auto-prose">DingTalk identity: ${esc(g.conversation_id)}</p>
 <label for="reportScope">Customer data this group may receive</label><select id="reportScope" onchange="document.getElementById('reportTeamChoices').classList.toggle('hidden',this.value==='all')"><option value="teams">Selected teams</option><option value="all" ${g.scopes.some(s=>s.kind==='all')?'selected':''}>All customers</option></select>
 <div id="reportTeamChoices" class="checklist ${g.scopes.some(s=>s.kind==='all')?'hidden':''}">${window.automationTeams.map(t=>`<label class="auto-check"><input class="reportTeam" type="checkbox" value="${esc(t)}" ${g.scopes.some(s=>s.kind==='team'&&s.value===t)?'checked':''}><span>${esc(t)}</span></label>`).join('')}</div>
 <label class="auto-check"><input id="reportActive" type="checkbox" ${g.active?'checked':''}><span>Allow reports to this group</span></label><label class="auto-check"><input id="reportChat" type="checkbox" ${g.chat_enabled!==false?'checked':''}><span>Allow interactive questions in this group</span></label><p class="helper">The Customer360 bot must be in the group to deliver reports. Turning off questions does not stop authorized reports.</p><div class="auto-actions"><button onclick="saveReportGroup(this)">Save group</button><button class="secondary" onclick="document.getElementById('groupEditor').innerHTML=''">Cancel</button></div></div>`;
 document.getElementById('groupEditor').scrollIntoView({behavior:'smooth',block:'start'});
}
async function saveReportGroup(button){button.disabled=true;try{const scope=document.getElementById('reportScope').value,name=document.getElementById('reportGroupName').value.trim();if(!name)throw new Error('Enter the group name.');
 await api('/access/api/groups',{method:'POST',body:JSON.stringify({conversation_id:selectedReportGroup.conversation_id,display_name:name,scope,team_names:scope==='teams'?[...document.querySelectorAll('.reportTeam:checked')].map(n=>n.value):[],active:document.getElementById('reportActive').checked,chat_enabled:document.getElementById('reportChat').checked,expected_revision:selectedReportGroup.revision})});await showAutomationAccess();
 }catch(e){error(e);button.disabled=false}}
async function showAutomationReports(run,id){automationEditor++;clearTimeout(automationTimer);window.automationRunView=null;try{
 const data=await api('/access/api/automation-runs/'+run+'/reports');
 document.getElementById('adminContent').innerHTML=`<button class="secondary" onclick="showAutomationRuns('${id}')">← Runs</button><div id="message"></div>
 ${data.reports.map(r=>`<div class="card"><h3>Report · ${esc(r.destination.display_name || r.destination.kind)}</h3><div style="white-space:pre-wrap">${esc(r.markdown)}</div><p>${r.files.map((f,i)=>`<a class="button secondary" href="/access/api/automation-reports/${r.job_id}/files/${i}">${esc(f.path.split('/').pop())}</a>`).join(' ')}</p><small>${fmt(r.records)} analysis records · ${r.coverage.map(c=>fmt(c.count)+' '+esc(c.status)).join(', ')}</small></div>`).join('')||'<div class="empty">No completed reports yet.</div>'}
 `;
 }catch(e){error(e)}}
"""

from .automation_activity_ui import ACTIVITY_CSS, ACTIVITY_SCRIPT

AUTOMATION_CSS += ACTIVITY_CSS
AUTOMATION_SCRIPT += ACTIVITY_SCRIPT
