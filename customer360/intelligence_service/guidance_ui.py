"""Published guidance library, editor and audit history for the access portal."""

GUIDANCE_SCRIPT = r"""
let runtimeAssets=[],selectedAsset=null,guidanceDirty=false,guidanceLoad=0,guidanceBusy=false;
const assetField=id=>document.getElementById('asset'+id);
async function adminStrategies(){
  if(!mayLeaveGuidance())return;guidanceDirty=false;
  activateTab('strategies');++traceLoad;const generation=++guidanceLoad;
  document.getElementById('adminContent').innerHTML=`<div class="section-heading"><div><h2>Instructions & Skills</h2><p class="muted">Published changes apply on the next request, including existing conversations.</p></div><button onclick="newRuntimeAsset()">+ New</button></div>
    <div class="guidance-layout"><aside class="guidance-library"><input id="assetSearch" aria-label="Search guidance" placeholder="Search guidance" oninput="renderRuntimeLibrary()"><select id="assetFilter" aria-label="Guidance type" onchange="renderRuntimeLibrary()"><option value="">All types</option><option value="instruction">Instructions</option><option value="skill">Skills</option></select><div id="runtimeAssetList"></div></aside>
    <section id="guidanceEditor"><div class="empty">Loading guidance…</div></section></div><div id="message" role="alert"></div>`;
  try{await loadRuntimeAssets();if(generation!==guidanceLoad)return;guidanceDirty=false;if(runtimeAssets.length)editRuntimeAsset(0);else newRuntimeAsset()}catch(e){error(e)}
}
async function loadRuntimeAssets(){const data=await api('/access/api/runtime-assets');runtimeAssets=data.assets||[];if(document.getElementById('runtimeAssetList'))renderRuntimeLibrary()}
function renderRuntimeLibrary(){
  const q=assetField('Search').value.toLowerCase(),type=assetField('Filter').value;
  document.getElementById('runtimeAssetList').innerHTML=runtimeAssets.map((x,i)=>({x,i})).filter(({x})=>(!type||x.asset_type===type)&&(!q||(x.display_name+' '+x.asset_id).toLowerCase().includes(q))).map(({x,i})=>`<button class="library-item ${selectedAsset?.asset_id===x.asset_id?'selected':''}" onclick="editRuntimeAsset(${i})"><strong>${esc(x.display_name)}</strong><span class="helper">${esc(x.asset_type)} · ${x.enabled&&x.published_revision_id?'Published':'Unpublished'}${x.published_revision_id&&x.latest_revision_id!==x.published_revision_id?' · Draft changes':''}</span></button>`).join('')||'<p class="empty">No matching guidance.</p>';
}
function mayLeaveGuidance(){if(guidanceBusy)return false;return !guidanceDirty||confirm('Discard unsaved edits?')}
function lockGuidance(){guidanceBusy=true;const controls=[...document.querySelectorAll('#guidanceEditor input,#guidanceEditor select,#guidanceEditor textarea,#guidanceEditor button')].map(node=>[node,node.disabled]);controls.forEach(([node])=>node.disabled=true);return ()=>{guidanceBusy=false;controls.forEach(([node,disabled])=>node.disabled=disabled)}}
function newRuntimeAsset(){if(!mayLeaveGuidance())return;selectedAsset=null;guidanceDirty=false;renderGuidanceEditor();renderRuntimeLibrary()}
function editRuntimeAsset(index){if(!mayLeaveGuidance())return;selectedAsset=runtimeAssets[index];guidanceDirty=false;renderGuidanceEditor();renderRuntimeLibrary();loadGuidanceHistory(selectedAsset.asset_id)}
function renderGuidanceEditor(){
  const x=selectedAsset;
  document.getElementById('guidanceEditor').innerHTML=`<div class="editor-card"><div class="section-heading"><h3>${x?esc(x.display_name):'New guidance'}</h3><span class="pill">${x?.enabled&&x?.published_revision_id?'Published':'Unpublished'}</span></div>
    <div class="row"><div><label for="assetId">ID</label><input id="assetId" value="${esc(x?.asset_id||'')}" ${x?'disabled':''} placeholder="sales-coaching"></div><div><label for="assetType">Type</label><select id="assetType" ${x?'disabled':''}><option value="instruction">Instruction</option><option value="skill">Skill</option></select></div></div>
    <label for="assetName">Name</label><input id="assetName" value="${esc(x?.display_name||'')}">
    <label for="assetContent">Instructions · Markdown</label><textarea id="assetContent" spellcheck="false">${esc(x?.latest_content||'')}</textarea>
    <div class="editor-actions"><span id="assetEditStatus" class="helper">${x?.latest_revision_id!==x?.published_revision_id?'Draft ready to publish':'Saved'}</span><button class="secondary" id="saveAsset" onclick="saveRuntimeAsset()">Save draft</button><button id="publishAsset" onclick="publishRuntimeAsset()" ${!x?.latest_revision_id||x?.latest_revision_id===x?.published_revision_id?'disabled':''}>Publish</button></div></div>
    <section class="editor-card"><h3>Change log</h3><div id="guidanceHistory">${x?'Loading changes…':'Changes appear after saving.'}</div></section>`;
  assetField('Type').value=x?.asset_type||'instruction';
  for(const key of ['Id','Type','Name','Content'])assetField(key).addEventListener('input',()=>{guidanceDirty=true;document.getElementById('publishAsset').disabled=true;assetField('EditStatus').textContent='Unsaved edits'});
}
async function loadGuidanceHistory(id){
  const generation=guidanceLoad;
  try{const data=await api('/access/api/runtime-assets/'+encodeURIComponent(id)+'/history');if(generation!==guidanceLoad||selectedAsset?.asset_id!==id||!document.getElementById('guidanceHistory'))return;
    document.getElementById('guidanceHistory').innerHTML=data.changes.map(c=>`<details class="change-entry"><summary><strong>${esc(c.action)}</strong><span>${esc(c.actor||'Unknown editor')}</span><time>${esc(new Date(c.created_at).toLocaleString())}</time></summary>${c.diff?.length?`<pre class="change-diff">${c.diff.map(line=>`<span class="${line.startsWith('+')&&!line.startsWith('+++')?'added':line.startsWith('-')&&!line.startsWith('---')?'removed':''}">${esc(line)}</span>`).join('')}</pre>`:'<p class="helper">'+(c.action==='Disabled'?'Removed from published guidance.':'No content changes.')+'</p>'}</details>`).join('')||'<p class="helper">No recorded changes.</p>';
  }catch(e){if(selectedAsset?.asset_id===id&&document.getElementById('guidanceHistory'))document.getElementById('guidanceHistory').innerHTML='<p class="error">'+esc(e.message)+'</p>'}
}
async function saveRuntimeAsset(){
  const id=assetField('Id').value.trim(),button=document.getElementById('saveAsset');if(!id){error(new Error('Enter an ID.'));return}const unlock=lockGuidance();
  try{await api('/access/api/runtime-assets/'+encodeURIComponent(id)+'/revisions',{method:'PUT',body:JSON.stringify({expected_revision_id:selectedAsset?.latest_revision_id||'',asset_type:assetField('Type').value,display_name:assetField('Name').value.trim(),content:assetField('Content').value})});guidanceDirty=false;await loadRuntimeAssets();guidanceBusy=false;editRuntimeAsset(runtimeAssets.findIndex(x=>x.asset_id===id));document.getElementById('message').innerHTML='<p class="success">Draft saved.</p>'}catch(e){error(e)}finally{unlock()}
}
async function publishRuntimeAsset(){
  if(guidanceDirty||!selectedAsset?.latest_revision_id)return;
  const id=selectedAsset.asset_id,revision=selectedAsset.latest_revision_id,button=document.getElementById('publishAsset');const unlock=lockGuidance();
  try{await api('/access/api/runtime-assets/'+encodeURIComponent(id)+'/publish',{method:'POST',body:JSON.stringify({revision_id:revision,enabled:true})});await loadRuntimeAssets();guidanceBusy=false;editRuntimeAsset(runtimeAssets.findIndex(x=>x.asset_id===id));document.getElementById('message').innerHTML='<p class="success">Published. Applies on each conversation’s next request.</p>'}catch(e){error(e)}finally{unlock()}
}
"""

GUIDANCE_CSS = """
.section-heading{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:18px}
.guidance-layout{display:grid;grid-template-columns:280px minmax(0,1fr);gap:24px;align-items:start}
.guidance-library{position:sticky;top:16px}.guidance-library select{margin:10px 0}
.library-item{display:block;width:100%;background:white;color:#17334b;text-align:left;border:1px solid #dce7ef;margin:8px 0;padding:14px;overflow-wrap:anywhere}
.library-item strong,.library-item span{display:block}.library-item.selected{background:#eaf5ff;border-color:#0877cf}
.editor-card{border:1px solid #dce7ef;border-radius:12px;padding:24px;margin-bottom:20px;min-width:0;background:white}
#assetContent{min-height:430px;font:14px/1.6 ui-monospace,monospace;resize:vertical;tab-size:2}
.editor-actions{display:flex;gap:8px;align-items:center;justify-content:flex-end;margin-top:14px}.editor-actions>span{margin-right:auto}
.change-entry{border-top:1px solid #e3eaf0;padding:14px 0}.change-entry summary{display:flex;gap:12px;align-items:center;cursor:pointer;flex-wrap:wrap}
.change-entry summary:before{content:'▸'}.change-entry[open]>summary:before{content:'▾'}.change-entry time{margin-left:auto;color:#6a7d8f;font-size:12px}
.change-diff{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;max-height:460px;overflow:auto}.change-diff span{display:block;min-height:1em}.change-diff .added{background:#e7f7ed;color:#145c34}.change-diff .removed{background:#fff0f0;color:#923838}
@media(max-width:850px){.guidance-layout{grid-template-columns:1fr}.guidance-library{position:static}.editor-card{padding:16px}.change-entry time{margin-left:0}}
"""
