"""One SDK authorization shared by the native employee and group pickers."""

DINGTALK_PICKER_SCRIPT = r"""
let dingtalkPickerReady=null;
function dingtalkPickerError(stage,error){
 const code=error?.errorCode??error?.errCode??error?.code??error?.error;
 const message=error?.errorMessage??error?.errMsg??error?.message??(typeof error==='string'?error:'');
 const detail=[code,message].filter(x=>typeof x==='string'||typeof x==='number').join(': ');
 return new Error(`${stage}${detail?' — '+detail.slice(0,600):' — DingTalk returned no error details.'}`);
}
async function openDingTalkPicker(kind,options){
 const name=kind==='employee'?'complexChoose':'chooseChat';
 if(!window.dd?.[name])throw new Error('Open Customer360 inside DingTalk to use the native selector.');
 if(!dingtalkPickerReady)dingtalkPickerReady=(async()=>{
  const config=await api('/access/api/dingtalk-picker-config',{method:'POST',body:JSON.stringify({url:location.href.split('#')[0]})});
  await new Promise((resolve,reject)=>{
   const timer=setTimeout(()=>reject(new Error('DingTalk authorization did not respond. Please reopen the page.')),15000);
   dd.error(error=>{clearTimeout(timer);reject(dingtalkPickerError('DingTalk selection authorization failed',error))});
   // Before config, SDK ready waits only for the bridge, not API authorization.
   dd.config(config);
   dd.ready(()=>{clearTimeout(timer);resolve()});
  });
 })();
 await dingtalkPickerReady;
 return new Promise((resolve,reject)=>{
  const failed=error=>reject(dingtalkPickerError('DingTalk '+name+' failed',error));
  try{
   const pending=dd[name]({...options,corpId:accessConfig.corpId,success:resolve,fail:failed});
   if(pending?.then)pending.then(resolve,failed);
  }catch(error){failed(error)}
 });
}
"""
