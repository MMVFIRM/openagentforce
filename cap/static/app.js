const $=id=>document.getElementById(id);
$('key').value=localStorage.getItem('openagentforce-api-key')||localStorage.getItem('cap-api-key')||'';
$('key').onchange=()=>localStorage.setItem('openagentforce-api-key',$('key').value.trim());
const api=async(path,options={})=>{const headers={'X-API-Key':$('key').value,'Content-Type':'application/json',...(options.headers||{})};const r=await fetch(path,{...options,headers});let body;try{body=await r.json()}catch{body={detail:await r.text()}}if(!r.ok)throw new Error(JSON.stringify(body));return body};
const show=(id,promise)=>{promise.then(x=>$(id).textContent=JSON.stringify(x,null,2)).catch(e=>$(id).textContent=e.message)};
$('status').onclick=()=>show('out',api('/api/status'));
$('connections').onclick=()=>show('sfout',api(`/api/salesforce/connections?environment=${encodeURIComponent($('env').value)}`));
$('objects').onclick=()=>show('sfout',api(`/api/salesforce/connections/${encodeURIComponent($('connector').value)}/objects?environment=${encodeURIComponent($('env').value)}`));
$('describe').onclick=()=>show('schemaout',api(`/api/salesforce/connections/${encodeURIComponent($('connector').value)}/objects/${encodeURIComponent($('object').value)}/describe?environment=${encodeURIComponent($('env').value)}`));
$('sync').onclick=()=>show('schemaout',api('/api/salesforce/sync',{method:'POST',body:JSON.stringify({environment:$('env').value,connector:$('connector').value,object_names:[$('object').value],per_object_limit:2000})}));
$('impact').onclick=()=>show('graphout',api('/api/salesforce/graph/impact',{method:'POST',body:JSON.stringify({environment:$('env').value,connector:$('connector').value,node_id:$('node').value,max_depth:3})}));
$('queen').onclick=()=>show('graphout',api('/api/salesforce/graph/queen',{method:'POST',body:JSON.stringify({environment:$('env').value,connector:$('connector').value,node_id:$('node').value,max_depth:5})}));

$('assistantRun').onclick=()=>show('assistantOut',api('/api/heisenberg/run',{method:'POST',body:JSON.stringify({environment:$('env').value,provider:$('provider').value,connector:$('assistantConnector').value,prompt:$('assistantPrompt').value,execute:$('assistantExecute').checked,idempotency_key:$('assistantIdem').value||null,max_steps:8})}));
