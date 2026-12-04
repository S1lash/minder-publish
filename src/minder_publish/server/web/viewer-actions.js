/* Owner quick actions use the same policy endpoints and private password editor as the library. */
import {copyOwnerSecret} from './secret-copy.js';
import {clearFeedback,describeError,isUncertainWrite,showFeedback} from './feedback.js';
import {clearPasswordEditors,mountPasswordEditors,passwordEditorControl} from './password-editor.js';

const DAY=86400;
const unknownChange='Could not confirm whether the change was saved. Check the current state before trying again.';
const savedRefresh='The change was saved. Refresh to see the latest information.';
export function mountViewerActions({root,drawer,api,getMaterial,getSettings,getSession,t,escape,date,onChanged,onDeleted,onError,notify}) {
  let generation=0,modal=null,busy=false,quickFeedback=null,needsRead=null;
  const label=key=>escape(t(key));
  const endpoint=()=>`/publications/${encodeURIComponent(getMaterial().id)}`;
  const current=()=>!!getSession()?.authenticated&&root.isConnected;
  const name=()=>getMaterial().title?.trim()||getMaterial().filename?.trim()||getMaterial().id;
  function clearSecrets(){
    generation++;
    root.querySelectorAll('[data-saved-password]').forEach(input=>{input.value='';});
    root.querySelectorAll('[data-saved-password-fallback]').forEach(panel=>{panel.hidden=true;});
    const button=root.querySelector('[data-owner-action="copy-password"]');
    if(button)button.disabled=!getMaterial()?.password_copy_available||busy||!!needsRead;
  }
  function close(){
    clearSecrets();
    if(!modal)return;
    const previous=modal;modal=null;
    clearPasswordEditors(previous);previous.close();previous.remove();
    if(needsRead&&current())render();
  }
  function showError(failure,output){
    if(failure.status===401){close();onError(failure);return;}
    if(output)showFeedback(output,describeError(failure,t),{scroll:true,dismissible:true});
    else onError(failure);
  }
  function areaFor(action){
    if(['password','remove-password','copy-password'].includes(action))return 'password';
    if(['extend','expiry'].includes(action))return 'expiry';
    return 'access';
  }
  function quickOutput(area){
    return root.querySelector(`[data-quick-error="${area}"]`);
  }
  function reportQuick(area,message,kind='error'){
    quickFeedback={area,message,kind};
    paintQuickFeedback(true);
  }
  function paintQuickFeedback(scroll=false){
    const {area,message,kind}=quickFeedback;
    const output=quickOutput(area);
    if(output)showFeedback(output,message,{kind,scroll,dismissible:!needsRead,onDismiss:()=>{quickFeedback=null;}});
  }
  function clearQuick(){
    if(quickFeedback){
      const output=quickOutput(quickFeedback.area);
      if(output)clearFeedback(output);
    }
    quickFeedback=null;
  }
  async function readCurrent(owner,area,committed){
    if(getSession()!==owner||!current())return false;
    try{
      const read=await onChanged();
      if(read===false||getSession()!==owner||!current())return false;
      needsRead=null;
      return true;
    }catch(failure){
      if(getSession()!==owner||!current())return false;
      if(failure.status===401){showError(failure);return false;}
      needsRead={area,committed};
      return false;
    }
  }
  function dialog(title,body,submit,perform,{danger=false,area='access'}={}){
    close();
    const owner=getSession();
    generation++;
    const element=document.createElement('dialog');modal=element;
    element.className='dialog viewer-action-dialog';element.setAttribute('aria-labelledby','viewer-action-title');
    element.innerHTML=`<form class="dialog-layout"><header class="dialog-head"><div><h2 id="viewer-action-title">${label(title)}</h2><p class="subtext">${escape(name())}</p></div></header><div class="dialog-body">${body}<p data-action-error class="callout error" role="alert" hidden></p></div><footer class="dialog-actions"><button type="button" data-action-cancel>${label('Cancel')}</button><button type="submit" class="${danger?'danger':'primary'}">${label(submit)}</button></footer></form>`;
    if(element.querySelector('[data-expiry-days]'))element.classList.add('dialog-stable');
    const sameOwner=()=>current()&&getSession()===owner;
    const active=()=>sameOwner()&&modal===element&&element.open;
    const output=element.querySelector('[data-action-error]');
    let checkMode=false,committed=false;
    element.querySelector('[data-action-cancel]').addEventListener('click',()=>{if(!busy)close();});
    element.addEventListener('cancel',event=>{event.preventDefault();if(!busy)close();});
    element.addEventListener('close',()=>{clearPasswordEditors(element);if(modal===element){modal=null;generation++;element.remove();}});
    element.querySelector('form').addEventListener('submit',async event=>{
      event.preventDefault();const form=event.currentTarget;
      if(!active()||busy||!checkMode&&!form.reportValidity())return;
      const controls=[...form.elements].map(control=>[control,control.disabled]);
      busy=true;form.setAttribute('aria-busy','true');
      controls.forEach(([control])=>{control.disabled=true;});
      clearFeedback(output);
      try{
        if(!checkMode){
          try{
            const result=await perform(form);
            committed=true;
            if(result?.removed){if(sameOwner()){close();onDeleted();}return;}
          }catch(failure){
            if(!sameOwner())return;
            if(!active()||!isUncertainWrite(failure)){
              if(active()||failure.status===401)showError(failure,output);
              return;
            }
          }
        }
        if(!sameOwner())return;
        const refreshed=await readCurrent(owner,area,committed);
        if(!sameOwner())return;
        if(refreshed){
          if(active())close();
          if(committed){clearQuick();notify('Saved.');}
          else reportQuick(area,t(unknownChange),'warning');
          return;
        }
        if(active()){
          checkMode=true;
          needsRead={area,committed};
          const message=t(committed?savedRefresh:unknownChange);
          quickFeedback={area,message,kind:'warning'};
          form.querySelector('[type=submit]').textContent=t('Check current state');
          showFeedback(output,message,{kind:'warning',scroll:true});
        }
      }finally{
        busy=false;form.removeAttribute('aria-busy');
        if(element.isConnected)controls.forEach(([control,disabled])=>{control.disabled=disabled;});
        if(checkMode&&active())form.querySelector('[type=submit]').focus();
        if(!modal&&current())render();
      }
    });
    document.body.append(element);element.showModal();
    mountPasswordEditors({root:element,getSession,getDialogEpoch:()=>generation,t,onError:failure=>showError(failure,output)});
    element.querySelector('input,select,[type=submit]')?.focus();
  }
  function expiryChoice({privateSharing=false}={}){
    const maximum=getSettings().ceilings.retention_days;
    const days=Math.min(7,maximum);
    return `${privateSharing?`<p class="callout">${label('A password lets recipients open this private material. Choose how long the shared link will remain available.')}</p>`:''}<label class="form-field"><span>${label('Expiry')}</span><select name="expiry" id="viewer-action-expiry" aria-label="${label('Expiry')}"><option value="default">${label('Use default')}</option><option value="days">${label('After a number of days')}</option><option value="never">${label('No expiry')}</option></select></label><label class="form-field" data-expiry-days hidden><span>${label('Days')}</span><input type="number" name="days" min="1" max="${maximum}" value="${days}" step="1" required disabled></label>`;
  }
  function wireExpiry(){
    const select=modal?.querySelector('[name=expiry]');if(!select)return;
    select.addEventListener('change',()=>{const panel=modal.querySelector('[data-expiry-days]');panel.hidden=select.value!=='days';panel.querySelector('input').disabled=panel.hidden;});
  }
  function readExpiry(form){
    const mode=form.elements.expiry.value;
    if(mode==='days')return {mode:'at',value:new Date(Date.now()+Number(form.elements.days.value)*DAY*1000).toISOString()};
    return {mode};
  }
  function passwordDialog(){
    const material=getMaterial();const sharing=material.access==='private';
    dialog(material.access==='password'?'Change publication password':'Set publication password',
      `<div class="form-field"><label for="viewer-new-password">${label('New publication password')}</label>${passwordEditorControl({name:'viewer-new-password',required:true,help:'Generate a password or enter your own. Save to apply it.',t,escape})}</div>${sharing?expiryChoice({privateSharing:true}):`<p class="subtext">${label('The current expiry and cleanup rules stay unchanged.')}</p>`}`,
      'Save password',form=>api(endpoint(),{method:'PATCH',body:{access:'password',password:form.elements.password.value,...(sharing?{expiry:readExpiry(form)}:{})}}),{area:'password'});
    wireExpiry();
  }
  function removePassword(){
    dialog('Remove publication password',`<p>${label('Choose who may open the material after removing its password. The current expiry and cleanup rules stay unchanged.')}</p><label class="checkbox-label"><input type="radio" name="access" value="link" required><span>${label('Anyone with the link')}</span></label><label class="checkbox-label"><input type="radio" name="access" value="private" required><span>${label('Only me')}</span></label>`,
      'Remove password',form=>api(endpoint(),{method:'PATCH',body:{access:form.elements.access.value}}),{danger:true,area:'password'});
  }
  async function copyPassword(button){
    const owner=getSession(),context=generation;
    const active=()=>current()&&getSession()===owner&&generation===context&&drawer.open;
    button.disabled=true;
    if(!needsRead)clearQuick();
    try{
      await copyOwnerSecret({isCurrent:active,load:()=>api(endpoint()+'/password-copy',{method:'POST'}),write:value=>navigator.clipboard.writeText(value),onCopied:()=>notify('Password copied.'),fallback:value=>{
        const panel=root.querySelector('[data-saved-password-fallback]');panel.hidden=false;
        const input=panel.querySelector('textarea');input.value=value;input.focus();input.select();
      }});
    }catch(failure){
      if(active()){
        if(failure.status===401)showError(failure);
        else reportQuick('password',describeError(failure,t));
      }
    }finally{if(active())button.disabled=false;}
  }
  async function quickMutation(button,perform){
    if(busy)return;
    const owner=getSession(),area=areaFor(button.dataset.ownerAction);
    const focus=document.activeElement===button;
    const actionKey=button.dataset.ownerAction;
    const days=button.dataset.days;
    let committed=false;
    busy=true;
    clearSecrets();
    root.querySelectorAll('button').forEach(control=>{control.disabled=true;});
    clearQuick();
    try{
      try{await perform();committed=true;}
      catch(failure){
        if(!current()||getSession()!==owner)return;
        if(!isUncertainWrite(failure)){
          if(failure.status===401)showError(failure);
          else reportQuick(area,describeError(failure,t));
          return;
        }
      }
      if(!current()||getSession()!==owner)return;
      const refreshed=await readCurrent(owner,area,committed);
      if(!current()||getSession()!==owner)return;
      if(refreshed&&committed)notify('Saved.');
      else{
        if(!refreshed)needsRead={area,committed};
        reportQuick(area,t(committed?savedRefresh:unknownChange),'warning');
      }
    }finally{
      busy=false;
      if(current()){
        render();
        if(focus&&drawer.open&&document.activeElement===document.body){
          const selector=days?`[data-owner-action="${actionKey}"][data-days="${days}"]`:`[data-owner-action="${actionKey}"]`;
          const replacement=needsRead?root.querySelector('[data-owner-action="check-state"]'):root.querySelector(selector);
          replacement?.focus();
        }
      }
    }
  }
  async function checkQuickState(){
    if(!needsRead)return;
    const owner=getSession(),{area,committed}=needsRead;
    busy=true;
    render();
    try{
      if(!await readCurrent(owner,area,committed)||!current()||getSession()!==owner)return;
      if(committed){clearQuick();notify('Saved.');}
      else reportQuick(area,t(unknownChange),'warning');
    }finally{
      busy=false;
      if(current()){
        render();
        const target=root.querySelector('[data-owner-action="check-state"]')||quickOutput(area);
        if(drawer.open&&document.activeElement===document.body)target?.focus();
      }
    }
  }
  function quickNotice(area){
    const read=needsRead?.area===area
      ? `<button type="button" data-owner-action="check-state" ${busy?'disabled':''}>${label('Check current state')}</button>`
      : '';
    return `<p data-quick-error="${area}" class="callout error" tabindex="-1" hidden></p>${read}`;
  }
  function render(){
    if(!current()||!getMaterial())return;
    clearSecrets();
    const material=getMaterial(),present=material.content_state==='present',protectedLink=material.access==='password';
    const maximum=getSettings().ceilings.retention_days*DAY*1000;
    const expiry=material.expires_at?new Date(material.expires_at).getTime():null;
    const now=Date.now();
    const presets=[1,7,30].filter(days=>days*DAY*1000+Math.max(now,expiry||now)-now<=maximum);
    const signedDays = new Intl.NumberFormat(document.documentElement.lang || 'en', {
      style: 'unit',
      unit: 'day',
      unitDisplay: 'long',
      signDisplay: 'always',
    });
    const presetButtons = presets.map(days =>
      `<button type="button" data-owner-action="extend" data-days="${days}" ${busy||needsRead?'disabled':''}>${escape(signedDays.format(days))}</button>`
    ).join('');
    const disabled=busy||needsRead?'disabled':'';
    const canCopy=material.password_copy_available&&!busy&&!needsRead;
    const managementOpen=root.querySelector('.viewer-danger-actions')?.open||needsRead?.area==='access';
    root.innerHTML=`
      <section class="viewer-section">
        <h2>${label('Password')}</h2>
        <div class="viewer-quick-actions">
          <button type="button" data-owner-action="password" ${disabled}>${label(protectedLink?'Change password':'Set password')}</button>
          ${protectedLink?`
            <button type="button" data-owner-action="copy-password" ${canCopy?'':'disabled'}>${label('Copy saved password')}</button>
            <button type="button" data-owner-action="remove-password" ${disabled}>${label('Remove password')}</button>
          `:''}
        </div>
        ${protectedLink&&!material.password_copy_available?`<p class="subtext">${label('This password has no saved copy. Set and save a new password to enable copying.')}</p>`:''}
        <div data-saved-password-fallback hidden>
          <label for="viewer-saved-password">${label('Copy this password')}</label>
          <textarea id="viewer-saved-password" data-saved-password readonly autocomplete="off" spellcheck="false" class="secret"></textarea>
          <button type="button" data-owner-action="hide-password">${label('Hide password')}</button>
        </div>
        ${quickNotice('password')}
      </section>
      <section class="viewer-section">
        <h2>${label('Expiry')}</h2>
        <p class="viewer-expiry-value">${escape(expiry?date(material.expires_at):t('No expiry'))}</p>
        ${present?`
          ${expiry?`<div class="viewer-expiry-presets">${presetButtons}</div>`:''}
          <div class="viewer-quick-actions">
            <button type="button" data-owner-action="expiry" ${disabled}>${label(expiry?'Change expiry':'Set expiry')}</button>
          </div>
          <p class="subtext">${label(expiry?'Time is added from now or the current expiry, whichever is later. Access and cleanup rules stay unchanged.':'Access and cleanup rules stay unchanged.')}${material.paused?' '+label('A paused material stays paused.'):''}</p>
        `:`<p class="subtext">${label('The file is no longer stored. Upload a new revision to restore content.')}</p>`}
        ${quickNotice('expiry')}
      </section>
      <section class="viewer-section">
        <details class="viewer-danger-actions" ${managementOpen?'open':''}>
          <summary>${label('Manage access and deletion')}</summary>
          <p class="subtext">${label('Pausing is reversible. Expiring closes access and follows the saved cleanup policy. Deleting removes the material and its files.')}</p>
          <div class="viewer-quick-actions">
            ${present?`
              <button type="button" data-owner-action="pause" ${disabled}>${label(material.paused?'Resume access':'Pause access')}</button>
              <button type="button" data-owner-action="expire" ${disabled}>${label('Expire now')}</button>
            `:''}
            <button type="button" class="danger" data-owner-action="delete" ${disabled}>${label('Delete material')}</button>
          </div>
          ${quickNotice('access')}
        </details>
      </section>`;
    if(quickFeedback)paintQuickFeedback();
    document.dispatchEvent(new Event('publish:formchange'));
  }
  root.addEventListener('click',async event=>{
    const button=event.target.closest('[data-owner-action]');if(!button||!root.contains(button)||button.disabled||!current()||busy)return;
    const action=button.dataset.ownerAction;
    if(needsRead&&action!=='check-state')return;
    switch(action){
      case 'check-state':await checkQuickState();break;
      case 'password':passwordDialog();break;
      case 'remove-password':removePassword();break;
      case 'copy-password':await copyPassword(button);break;
      case 'hide-password':clearSecrets();break;
      case 'expiry':dialog('Change expiry',expiryChoice(),'Save',form=>api(endpoint(),{method:'PATCH',body:{expiry:readExpiry(form)}}),{area:'expiry'});wireExpiry();break;
      case 'extend':await quickMutation(button,()=>api(endpoint()+'/extend',{method:'POST',body:{seconds:Number(button.dataset.days)*DAY}}));break;
      case 'pause':await quickMutation(button,()=>api(endpoint()+'/pause',{method:'POST',body:{paused:!getMaterial().paused}}));break;
      case 'expire':dialog('Expire now',`<p>${label('Access closes now. The saved cleanup policy may delete the files, including saved versions.')}</p>`,'Expire now',()=>api(endpoint()+'/expire',{method:'POST',body:{}}),{danger:true});break;
      case 'delete':dialog('Delete material',`<p>${label('Delete this material and all its saved versions? Access closes immediately. File cleanup may finish in the background.')}</p>`,'Delete material',async()=>{await api(endpoint(),{method:'DELETE'});return {removed:true};},{danger:true});break;
    }
  });
  return {render,close,clearSecrets};
}
