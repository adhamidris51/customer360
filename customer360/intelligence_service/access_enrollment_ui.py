"""Native DingTalk employee selection and administrator access choices."""

ENROLLMENT_SCRIPT = r"""
let enrollmentEmployee=null;
let enrollmentLookupTimer=null;
async function showEnrollment(){
 if(!activateTab('access'))return;
 enrollmentEmployee=null;
 document.getElementById('adminContent').innerHTML=`<div class="card">
 <button class="secondary" onclick="adminAccess()">← Access requests</button><h2>Add employee</h2>
 <p>Choose a colleague in DingTalk, set their access, and send the usual welcome message.</p>
 <button id="chooseEmployee" onclick="pickEmployee(this)">Choose employee in DingTalk</button>
 <p id="selectedEmployee" aria-live="polite">No employee selected.</p>
 <label for="enrollmentRole">Access level</label><select id="enrollmentRole" onchange="enrollmentRoleChanged()"><option value="">Choose access level</option></select>
 <p id="enrollmentRoleHelp" class="helper"></p>
 <div id="enrollmentScopeBlock" class="hidden"><label for="enrollmentScope">Customer access</label>
 <select id="enrollmentScope" onchange="enrollmentScopeChanged()"></select></div>
 <div id="enrollmentHandlerBlock" class="hidden"><label for="enrollmentHandler">Employee's CRM handler</label>
 <input id="enrollmentHandler" list="enrollmentHandlers" autocomplete="off" oninput="enrollmentHandlers()"><datalist id="enrollmentHandlers"></datalist></div>
 <div id="enrollmentTeamsBlock" class="hidden"><label for="enrollmentTeams">Teams</label><select id="enrollmentTeams" multiple></select><p class="helper">Select every team this employee may access.</p></div>
 <label id="enrollmentScheduleBlock" class="hidden" style="display:none;align-items:center;gap:8px"><input id="enrollmentSchedule" type="checkbox" style="width:auto;margin:0">Allow recurring schedules and shared workflow management</label>
 <label for="enrollmentGuidance">Shared Instructions & Skills</label><select id="enrollmentGuidance"><option value="default">Use access-level defaults / copied permissions</option><option value="yes">Allow management</option><option value="no">Do not allow management</option></select>
 <p class="helper">Allows creating, editing and publishing shared instructions and skills for the bot. Independent of customer access and scheduling.</p>
 <label for="enrollmentChat">Bot interaction</label><select id="enrollmentChat"><option value="chat">Chat and reports</option><option value="reports">Reports only</option></select>
 <p class="helper">Reports only keeps report delivery enabled and politely declines incoming chat requests. Recurring schedules are separate. Existing accounts are not overwritten.</p>
 <button id="grantEmployee" disabled onclick="enrollEmployee(this)">Grant access & send welcome</button>
 <div id="enrollmentMessage" aria-live="polite"></div></div>`;
 try{
  const options=await api('/access/api/options');
  document.getElementById('enrollmentRole').innerHTML+='<option value="same_as_me">Same access as me</option>'+options.roles.map(x=>`<option value="${esc(x.role)}">${esc(x.label)}</option>`).join('');
  document.getElementById('enrollmentTeams').innerHTML=options.teams.map(x=>`<option value="${esc(x)}">${esc(x)}</option>`).join('');
 }catch(e){error(e,'enrollmentMessage')}
}
async function pickEmployee(button){button.disabled=true;try{
 const selection=await openDingTalkPicker('employee',{title:'Choose employee',multiple:false,maxUsers:1,responseUserOnly:true,showLabelPick:false,showOrgEcological:false});
 if(selection?.users?.length!==1||!selection.users[0].emplId)throw new Error('Choose one employee from your company.');
 const employee=await api('/access/api/employees/resolve',{method:'POST',body:JSON.stringify({staff_id:selection.users[0].emplId})});
 enrollmentEmployee=employee;
 document.getElementById('selectedEmployee').textContent=employee.display_name;
 document.getElementById('enrollmentMessage').textContent='';
 document.getElementById('grantEmployee').disabled=false;
 }catch(e){error(e,'enrollmentMessage')}finally{button.disabled=false}}
function enrollmentRoleChanged(){
 const role=document.getElementById('enrollmentRole').value;
 const scope=document.getElementById('enrollmentScope');
 const fixed=role==='admin'||role==='same_as_me';
 document.getElementById('enrollmentScopeBlock').classList.toggle('hidden',!role||fixed);
 scope.innerHTML=role==='agent'?'<option value="agent">Own customer portfolio</option>':role==='team_leader'?'<option value="team">Selected teams</option>':'<option value="">Choose customer access</option><option value="team">Selected teams</option><option value="all">All customers</option>';
 document.getElementById('enrollmentHandlerBlock').classList.toggle('hidden',!['agent','team_leader'].includes(role));
 document.getElementById('enrollmentScheduleBlock').style.display=role&&!['same_as_me'].includes(role)?'flex':'none';
 document.getElementById('enrollmentScheduleBlock').classList.remove('hidden');
 document.getElementById('enrollmentSchedule').checked=false;
 document.getElementById('enrollmentRoleHelp').textContent=role==='same_as_me'?'Copies your current role, permissions and customer access, including scheduling if enabled.':role==='admin'?'All customers, access administration, usage audit and shared skill management. Enable recurring schedules separately if needed.':'';
 enrollmentScopeChanged();
}
function enrollmentScopeChanged(){const role=document.getElementById('enrollmentRole').value;
 document.getElementById('enrollmentTeamsBlock').classList.toggle('hidden',!role||['same_as_me','admin'].includes(role)||document.getElementById('enrollmentScope').value!=='team')}
function enrollmentHandlers(){clearTimeout(enrollmentLookupTimer);const q=document.getElementById('enrollmentHandler').value.trim();
 if(q.length<2)return;
 enrollmentLookupTimer=setTimeout(async()=>{try{const data=await api('/access/api/crm-handlers?q='+encodeURIComponent(q));const input=document.getElementById('enrollmentHandler');if(input&&input.value.trim()===q)document.getElementById('enrollmentHandlers').innerHTML=data.handlers.map(x=>`<option value="${esc(x)}">`).join('')}catch(e){error(e,'enrollmentMessage')}},180)}
async function enrollEmployee(button){
 if(!enrollmentEmployee)return;
 const role=document.getElementById('enrollmentRole').value;
 if(!role){error(new Error('Choose an access level.'),'enrollmentMessage');return}
 const guidance=document.getElementById('enrollmentGuidance').value;
 const payload={guidance_management:guidance==='default'?null:guidance==='yes',staff_id:enrollmentEmployee.staff_id,role,scope_kind:document.getElementById('enrollmentScope').value||null,
 crm_username:document.getElementById('enrollmentHandler').value.trim()||null,
 team_names:[...document.getElementById('enrollmentTeams').selectedOptions].map(x=>x.value),recurring_schedules:document.getElementById('enrollmentSchedule').checked,chat_enabled:document.getElementById('enrollmentChat').value==='chat'};
 button.disabled=true;document.getElementById('chooseEmployee').disabled=true;
 try{
  const result=await api('/access/api/employees/grant',{method:'POST',body:JSON.stringify(payload)});
  document.getElementById('enrollmentMessage').className='success';
  document.getElementById('enrollmentMessage').textContent=result.employee+' now has access. Their welcome message is queued for delivery.';
  button.textContent='Access granted';
 }catch(e){error(new Error(e.message+' If the connection was interrupted, check access status before submitting again.'),'enrollmentMessage');button.disabled=false;document.getElementById('chooseEmployee').disabled=false}
}
async function showEmployeeAccess(){
 if(!activateTab('access'))return;
 document.getElementById('adminContent').innerHTML=`<div class="card"><button class="secondary" onclick="adminAccess()">← Access</button><h2>Employee permissions</h2>
 <p>Reports only blocks new AI requests while keeping authorized reports enabled. Existing conversations are retained. Work already running is not cancelled.</p>
 <label for="employeeSearch">Find employee</label><input id="employeeSearch" placeholder="Name or CRM handler" oninput="filterEmployeeAccess()">
 <div id="employeeAccessMessage" aria-live="polite"></div><div style="overflow:auto"><table><thead><tr><th>Employee</th><th>Role</th><th>Bot interaction</th><th>Action</th><th>Shared Instructions & Skills</th></tr></thead><tbody id="employeeAccessRows"></tbody></table></div></div>`;
 try{
  const data=await api('/access/api/employees');
  document.getElementById('employeeAccessRows').innerHTML=data.employees.map(e=>`<tr data-employee-search="${esc((e.display_name+' '+(e.crm_username||'')).toLowerCase())}">
  <td>${esc(e.display_name||e.staff_id)}<div class="muted">${esc(e.crm_username||'')}${e.active?'':' · Account suspended'}</div></td>
  <td>${esc(e.role)}</td><td data-chat-mode>${e.chat_enabled===false?'Reports only':'Chat and reports'}</td>
  <td><button data-principal="${esc(e.principal_id)}" data-chat-enabled="${e.chat_enabled!==false}" onclick="changeEmployeeChat(this)">${e.chat_enabled===false?'Enable chat':'Set reports only'}</button></td><td><label style="display:flex;align-items:center;gap:8px"><input type="checkbox" style="width:auto;margin:0" data-principal="${esc(e.principal_id)}" ${e.permissions.includes('strategies.manage')?'checked':''} onchange="changeEmployeeGuidance(this)">Allow management</label></td></tr>`).join('');
 }catch(e){error(e,'employeeAccessMessage')}
}
async function changeEmployeeGuidance(input){
 const enabled=input.checked;input.disabled=true;
 try{
  const result=await api('/access/api/employees/'+encodeURIComponent(input.dataset.principal)+'/guidance',{method:'PUT',body:JSON.stringify({enabled})});
  input.checked=result.enabled;
  const message=document.getElementById('employeeAccessMessage');message.className='success';message.textContent='Saved. Shared Instructions & Skills management '+(result.enabled?'enabled':'disabled')+'. Customer access and scheduling are unchanged.';
 }catch(e){input.checked=!enabled;error(e,'employeeAccessMessage')}finally{input.disabled=false}
}
function filterEmployeeAccess(){const q=document.getElementById('employeeSearch').value.toLowerCase().trim();document.querySelectorAll('[data-employee-search]').forEach(row=>{row.hidden=!row.dataset.employeeSearch.includes(q)})}
async function changeEmployeeChat(button){
 const enabled=button.dataset.chatEnabled!=='true';button.disabled=true;
 try{
  const result=await api('/access/api/employees/'+encodeURIComponent(button.dataset.principal)+'/chat',{method:'PUT',body:JSON.stringify({chat_enabled:enabled})});
  button.dataset.chatEnabled=String(result.chat_enabled);button.textContent=result.chat_enabled?'Set reports only':'Enable chat';
  button.closest('tr').querySelector('[data-chat-mode]').textContent=result.chat_enabled?'Chat and reports':'Reports only';
  const message=document.getElementById('employeeAccessMessage');message.className='success';message.textContent='Saved. This applies to new messages; report access is unchanged.';
 }catch(e){error(e,'employeeAccessMessage')}finally{button.disabled=false}
}
"""
