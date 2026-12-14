"""Run and case inspection kept separate from the automation editor."""

ACTIVITY_CSS = r"""
.auto-queue-scroll{overflow:auto}.auto-queue-table{width:100%;border-collapse:collapse;font-size:14px}
.auto-queue-table th,.auto-queue-table td{text-align:left;padding:12px;border-bottom:1px solid #e2ecf4;vertical-align:top}
.auto-queue-table td{overflow-wrap:anywhere;max-width:280px}.auto-queue-table button{margin:0;font-size:13px}
.auto-stage-list{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}.auto-stage-list span{background:#edf5fc;padding:8px;border-radius:8px}
.auto-case-source{padding:12px 0;border-bottom:1px solid #e2ecf4}.auto-case-source summary{cursor:pointer}
"""

ACTIVITY_SCRIPT = r"""
const autoPhaseNames={task:'Agentic task',plan:'Plan the selection',preview:'Build preview list',cohort:'Preview cases',select:'Select run cases',analyze:'Analyze cases',report:'Consolidate reports',deliver:'Deliver reports'};
function automationLink(){const q=new URLSearchParams(location.hash.slice(1));const id=q.get('automation');if(!/^[a-f0-9]{32}$/.test(id||''))return false;openAutomationLink(id,q.get('run'));return true}
async function openAutomationLink(id,run){await showAutomations();history.replaceState(null,'',location.pathname+location.search);if(!automationRows.some(a=>a.automation_id===id)){error(new Error('Automation is not available in your access.'));return}if(/^[a-f0-9]{32}$/.test(run||''))await showAutomationRuns(id,run);else await showAutomationRuns(id)}
function autoJobReuse(j){if(!j.record_id)return '—';const available=j.available_at_start?.length??Number(j.available_prior_count||0);return `${fmt(available)} prior ${j.available_at_start?'at start':'available now'} · ${j.used_prior_ids?fmt(j.used_prior_ids.length)+' used (reported)':'use not recorded yet'}`}
async function showAutomationQueue(run,id,phase=''){
 automationEditor++;clearTimeout(automationTimer);window.automationRunView='queue:'+run;
 window.automationQueue={run,id,after:'',back:[],next:null};
 document.getElementById('adminContent').innerHTML=`<div class="automation-page"><button class="secondary auto-back" onclick="showAutomationRuns('${id}')">← Overview</button><div id="message"></div>
 <div class="card"><h2>Technical details</h2><div id="autoQueueSummary" aria-live="polite"></div><div class="row"><div><label for="autoQueuePhase">Work stage</label><select id="autoQueuePhase" onchange="resetAutomationQueue()"><option value="">All stages</option>${Object.entries(autoPhaseNames).map(([v,l])=>`<option value="${v}" ${phase===v?'selected':''}>${l}</option>`).join('')}</select></div><div><label for="autoQueueStatus">Job status</label><select id="autoQueueStatus" onchange="resetAutomationQueue()">${['','pending','running','completed','failed','uncertain','interrupted','cancelled'].map(s=>`<option value="${s}">${s||'All statuses'}</option>`).join('')}</select></div></div>
 <p class="helper">Available previous work is not proof of reuse. Used sources and newly examined calls are reported by Codex; their IDs are validated. This does not measure token savings.</p>
 <button class="secondary" onclick="loadAutomationQueue()">Refresh</button><div class="auto-queue-scroll"><table class="auto-queue-table"><thead><tr><th>Stage / case</th><th>Status</th><th>Previous work</th><th>Worker / attempt</th><th>Details</th></tr></thead><tbody id="autoQueueRows"></tbody></table></div>
 <div class="auto-actions"><button id="autoQueueBack" class="secondary" onclick="pageAutomationQueue(false)">Previous page</button><button id="autoQueueNext" class="secondary" onclick="pageAutomationQueue(true)">Next page</button></div></div><div id="autoCaseDetail"></div></div>`;
 await loadAutomationQueue();
}
function resetAutomationQueue(){automationQueue.after='';automationQueue.back=[];loadAutomationQueue()}
function pageAutomationQueue(next){if(next){automationQueue.back.push(automationQueue.after);automationQueue.after=automationQueue.next}else automationQueue.after=automationQueue.back.pop()||'';loadAutomationQueue()}
async function loadAutomationQueue(){const q=window.automationQueue,view=window.automationRunView;if(view!=='queue:'+q?.run)return;clearTimeout(automationTimer);const generation=++automationEditor;
 try{const params=new URLSearchParams({after:q.after,phase:document.getElementById('autoQueuePhase').value,status:document.getElementById('autoQueueStatus').value});
 const data=await api('/access/api/automation-runs/'+q.run+'/queue?'+params);if(generation!==automationEditor||window.automationRunView!==view)return;
 q.next=data.next_cursor;document.getElementById('autoQueueBack').disabled=!q.back.length;document.getElementById('autoQueueNext').disabled=!q.next;
 document.getElementById('autoQueueSummary').innerHTML=`<h3>${esc(data.name)}</h3><p>${esc(data.status.replaceAll('_',' '))}${data.paused?' · paused':''} · Selection as of ${esc(autoDate(data.as_of,data.timezone))}</p><div class="auto-stage-list">${data.counts.map(c=>`<span>${esc(autoPhaseNames[c.phase]||c.phase)}: ${fmt(c.count)} ${esc(c.status)}</span>`).join('')}</div>${(data.progress_cards||[data.progress_card]).filter(Boolean).map(p=>`<p class="${p.error||p.status==='uncertain'?'error':'helper'}">${p.destination?'Report destination card':'Originating chat card'} · ${esc(p.status)} · Last accepted update: ${esc(autoDate(p.last_update,data.timezone))}${p.error?'<br>'+esc(p.error):''}${p.status==='uncertain'?'<br>Creation is unconfirmed; it will not be repeated automatically.':''}</p>`).join('')}
`;
 document.getElementById('autoQueueRows').innerHTML=data.jobs.map(j=>`<tr><td>${esc(autoPhaseNames[j.phase]||j.phase)}${j.record_id?`<br><strong>Record ${esc(j.record_id)}</strong>${j.item_key!==j.record_id?`<br><small>Call ${esc(j.item_key)}</small>`:''}`:''}</td><td>${esc(j.status)}${j.heartbeat_at?`<br><small>Heartbeat ${esc(autoDate(j.heartbeat_at,data.timezone))}</small>`:''}${j.error?`<details><summary>Error</summary><p class="auto-prose">${esc(j.error)}</p></details>`:''}</td><td>${autoJobReuse(j)}</td><td>${esc(j.worker_id||'Not assigned')}<br>Attempt ${fmt(j.attempt)}</td><td>${j.record_id?`<button class="secondary" onclick="showAutomationCase('${q.run}','${j.job_id}')">Sources & work</button>`:''}${j.phase==='analyze'&&j.status==='completed'?`<br><a href="/access/api/automation-runs/${q.run}/jobs/${j.job_id}/result" target="_blank" rel="noopener">Full case result</a>`:''}${(automationMe.permissions||[]).includes('access.manage')&&j.attempt>0&&['task','plan','analyze','report'].includes(j.phase)?`<br><button class="secondary" onclick="openAutomationTrace('${j.job_id}',${j.attempt})">Execution trace</button>`:''}</td></tr>`).join('')||'<tr><td colspan="5">No jobs match these filters.</td></tr>';
 if(['pending','running'].includes(data.status))automationTimer=setTimeout(loadAutomationQueue,10000);
 }catch(e){if(generation===automationEditor){error(e);automationTimer=setTimeout(loadAutomationQueue,10000)}}
}
function openAutomationTrace(job,attempt){clearTimeout(automationTimer);window.automationRunView=null;if(activateTab('usage'))usageDetail('automation-'+job+'-'+attempt)}
async function showAutomationCase(run,job,after=''){
 const box=document.getElementById('autoCaseDetail');if(!box)return;window.automationCaseView=job;try{
 const d=await api('/access/api/automation-runs/'+run+'/jobs/'+job+'/context?after='+encodeURIComponent(after));if(window.automationCaseView!==job||document.getElementById('autoCaseDetail')!==box)return;
 const c=d.analysis_context,p=d.reuse_provenance;
 box.innerHTML=`<div class="card"><h3>Record ${esc(d.record_id)} · sources & work</h3><p>${fmt(d.current_call_count)} calls currently in the customer record. This is inventory, not a requirement to read every call.</p>
 ${c?`<p><strong>Reuse decision:</strong> ${esc(c.reuse_reason)}</p><p><strong>New work:</strong> ${esc(c.new_work)}</p><p><strong>Calls examined in this job (reported):</strong> ${c.calls_examined.map(esc).join(', ')||'None reported'}</p><p><strong>Remaining gaps:</strong> ${c.remaining_gaps.map(esc).join(' · ')||'None reported'}</p><p>${fmt(p?.used_prior_ids?.length||0)} prior analyses used out of ${fmt(p?.available_prior_ids?.length||0)} available at analysis start.</p>`:'<p>No reuse decision has been recorded for this case yet. Legacy results may not include this information.</p>'}
 <h3>Previous analyses available now</h3><p class="helper">Changed source metadata calls for review; unchanged metadata does not guarantee that an older analysis covers the current question. Unknown means the older result has no source snapshot.</p>
 ${d.previous.map(x=>`<details class="auto-case-source"><summary>${esc(x.name)} · ${esc(new Date(x.completed_at).toLocaleString())} · sources ${esc(x.source_comparison)}${p?.used_prior_ids?.includes(x.job_id)?' · used in this case':''}</summary><p class="auto-prose">${esc(x.instructions)}</p><p>Instruction revision ${esc(x.revision??'unknown')} · Analysis ${esc(x.job_id)}</p>${x.analysis_context?`<p>${esc(x.analysis_context.new_work||'')}</p><p>Reviewed calls: ${(x.analysis_context.calls_examined||[]).map(esc).join(', ')||'None reported'}</p>`:''}</details>`).join('')||'<p>No earlier completed analyses on this page.</p>'}
 ${d.next_cursor?`<button class="secondary" onclick="showAutomationCase('${run}','${job}','${d.next_cursor}')">More previous analyses</button>`:''}<button class="secondary" onclick="document.getElementById('autoCaseDetail').innerHTML='';window.automationCaseView=null">Close case details</button></div>`;
 if(!after)box.scrollIntoView({behavior:'smooth',block:'start'});
 }catch(e){error(e)}
}
"""
