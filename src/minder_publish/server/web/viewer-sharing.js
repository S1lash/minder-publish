import {previewModeOptions, previewPolicyLabel} from './preview-policy.js';
import {FeedbackError,clearFeedback,describeError,isUncertainWrite,showFeedback} from './feedback.js';

const unknownChange='Could not confirm whether the change was saved. Check the current state before trying again.';
const savedRefresh='The change was saved. Refresh to see the latest information.';

/* Explicit version links preserve material policy and never reserve historical bytes. */
export function mountVersionSharing({root,api,getMaterial,getSelected,getPreviewDefault,getSession,t,escape,onChanged,onPreviewChanged,onError,notify,showManualCopy}) {
  let modal=null,generation=0,busy=false;
  const pendingReads=new Map();
  const label=key=>escape(t(key));
  const current=()=>root.isConnected&&!!getSession()?.authenticated;
  const sharingPath=(material,revision)=>`/publications/${encodeURIComponent(material.id)}/revisions/${encodeURIComponent(revision.revision_id)}/sharing`;
  function close(){
    generation++;
    if(modal){
      const previous=modal;modal=null;
      previous.close();previous.remove();
      if(pendingReads.has(getSelected()?.revision_id))render();
    }
  }
  function error(failure){
    if(failure.status===401){close();onError(failure);return;}
    const output=modal?.querySelector('[role=alert]')||root.querySelector('[data-version-error]');
    if(output)showFeedback(output,describeError(failure,t),{
      scroll:true,dismissible:!pendingReads.has(getSelected()?.revision_id),
    });else onError(failure);
  }
  async function copy(url){
    if(!current())return;
    if(typeof url!=='string'||!url)throw new FeedbackError(t('Could not complete the request.'));
    const owner=getSession(),context=generation;
    const active=()=>current()&&getSession()===owner&&context===generation;
    try{await navigator.clipboard.writeText(url);if(active())notify('Version link copied.');}
    catch { if (active()) showManualCopy(url, t('Copy this link')); }
  }
  function confirm(enabled){
    if(busy||!current())return;close();
    const owner=getSession(),revision=getSelected(),material=getMaterial();
    const sameOwner=()=>current()&&getSession()===owner;
    const sameRevision=()=>sameOwner()&&getSelected()?.revision_id===revision.revision_id;
    const element=document.createElement('dialog');modal=element;element.className='dialog viewer-action-dialog';
    element.setAttribute('aria-labelledby','version-sharing-title');
    element.innerHTML=`<form><header class="dialog-head"><h2 id="version-sharing-title">${label(enabled?'Share this version':'Stop sharing this version')}</h2></header><div class="dialog-body"><p><strong>${escape(t('Version {version}',{version:revision.sequence}))}</strong></p><p>${label(enabled?'This link opens these exact files. The material’s current access, password and expiry still apply.':'The version link will stop opening for guests. The material link and saved files stay unchanged.')}</p>${enabled?`<p class="subtext">${label('Sharing does not reserve files. History cleanup can remove this version when its age, count or storage limit is reached.')}</p>${material.access==='private'?`<p class="callout">${label('This material is private. Its version link also requires owner sign-in.')}</p>`:''}`:''}<p class="callout error" role="alert" hidden></p></div><footer class="dialog-actions"><button type="button" data-sharing-cancel>${label('Cancel')}</button><button type="submit" class="${enabled?'primary':'danger'}">${label(enabled?'Share and copy link':'Stop sharing')}</button></footer></form>`;
    const active=()=>sameRevision()&&modal===element&&element.open;
    const output=element.querySelector('[role=alert]');
    let checking=false,result;
    element.querySelector('[data-sharing-cancel]').addEventListener('click',()=>{if(!busy)close();});
    element.addEventListener('cancel',event=>{event.preventDefault();if(!busy)close();});
    element.addEventListener('close',()=>{if(modal===element){modal=null;generation++;element.remove();}});
    element.querySelector('form').addEventListener('submit',async event=>{
      event.preventDefault();if(!active()||busy)return;
      const form=event.currentTarget,controls=[...form.elements];
      busy=true;
      form.setAttribute('aria-busy','true');
      controls.forEach(control=>{control.disabled=true;});
      clearFeedback(output);
      try{
        if(!checking){
          try{result=await api(sharingPath(material,revision),{method:'POST',body:{enabled}});}
          catch(failure){
            if(!isUncertainWrite(failure)||!active()){
              if(active()||failure.status===401&&sameOwner())error(failure);
              return;
            }
          }
        }
        if(!sameOwner())return;
        let refreshed;
        try{refreshed=await onChanged();}
        catch(failure){
          if(failure.status===401&&sameOwner()){error(failure);return;}
          refreshed=false;
        }
        if(!sameRevision())return;
        if(refreshed===false){
          const message=result?savedRefresh:unknownChange;
          pendingReads.set(revision.revision_id,message);
          if(active()){
            checking=true;
            form.querySelector('[type=submit]').textContent=t('Check current state');
            showFeedback(output,t(message),{kind:'warning',scroll:true});
          }
          return;
        }
        pendingReads.clear();
        if(!active())return;
        const saved=getSelected();
        close();
        if(saved.shared===enabled){
          if(enabled){
            try{await copy(saved.version_url||result?.version_url);}
            catch(failure){if(sameRevision())error(failure);}
          }else notify('Version sharing stopped.');
        }else if(!result)showVersionWarning(t(unknownChange));
      }finally{
        busy=false;
        form.removeAttribute('aria-busy');
        if(element.isConnected)controls.forEach(control=>{control.disabled=false;});
        if(checking&&active())form.querySelector('[type=submit]').focus();
        if(!modal&&pendingReads.has(revision.revision_id)&&sameRevision())render();
      }
    });
    document.body.append(element);element.showModal();element.querySelector(enabled?'[type=submit]':'[data-sharing-cancel]').focus();
  }
  function showVersionWarning(message){
    const output=root.querySelector('[data-version-error]');
    if(output)showFeedback(output,message,{
      kind:'warning',scroll:true,dismissible:!pendingReads.has(getSelected()?.revision_id),
    });
  }
  async function checkVersionState(){
    const revisionId=getSelected()?.revision_id,owner=getSession();
    const message=pendingReads.get(revisionId);
    if(!message)return;
    const button=root.querySelector('[data-version-action="check-state"]');
    busy=true;
    button.disabled=true;
    try{
      const refreshed=await onChanged();
      if(refreshed===false||!current()||getSession()!==owner||getSelected()?.revision_id!==revisionId)return;
      pendingReads.clear();
      render();
      const output=root.querySelector('[data-version-error]');
      if(message===savedRefresh)notify('Saved.');
      else{
        showVersionWarning(t(message));
        output?.focus();
      }
    }catch(failure){
      if(current()&&getSession()===owner)error(failure);
    }finally{
      busy=false;
      if(button.isConnected)button.disabled=false;
    }
  }
  function render(){
    generation++;
    const revision=getSelected();
    if(!current()||!revision?.available){root.replaceChildren();root.hidden=true;return;}
    root.hidden=false;
    const pending=pendingReads.get(revision.revision_id);
    const disabled=pending?'disabled':'';
    root.innerHTML=`<div class="viewer-section-head"><h3>${escape(t('Version {version}',{version:revision.sequence}))}</h3><span class="subtext">${label(revision.shared?'Version link enabled':'Version link off')}</span></div><div class="viewer-quick-actions">${revision.shared?`<button type="button" data-version-action="copy">${label('Copy version link')}</button><button type="button" data-version-action="stop" ${disabled}>${label('Stop sharing')}</button>`:`<button type="button" data-version-action="share" ${disabled}>${label('Share this version')}</button>`}</div>${revision.shared?`<div class="viewer-version-preview"><label for="viewer-version-preview-mode">${label(previewPolicyLabel)}</label><select id="viewer-version-preview-mode" ${disabled}>${previewModeOptions(t,escape,revision.preview_mode,getPreviewDefault())}</select></div>`:''}<p class="subtext">${label('Uses the material’s access rules. History cleanup may remove the files; sharing does not keep them forever.')}</p><p class="callout error" data-version-error role="alert" tabindex="-1" hidden></p>${pending?`<button type="button" data-version-action="check-state">${label('Check current state')}</button>`:''}`;
    if(pending)showFeedback(root.querySelector('[data-version-error]'),t(pending),{kind:'warning'});
  }
  root.addEventListener('change',async event=>{
    const control=event.target.closest('#viewer-version-preview-mode');
    if(!control||!current()||busy)return;
    const revision=getSelected(),owner=getSession(),context=generation;
    const item=getMaterial(),target=control.value;
    const focus=document.activeElement===control;
    if(!revision?.shared||pendingReads.has(revision.revision_id)||target===revision.preview_mode)return;
    const actions=[...root.querySelectorAll('[data-version-action]')];
    const alert=root.querySelector('[data-version-error]');
    busy=true;
    control.disabled=true;
    actions.forEach(action=>{action.disabled=true;});
    clearFeedback(alert);
    const active=()=>current()&&getSession()===owner&&generation===context&&control.isConnected;
    let failed=false;
    try{
      const result=await api(sharingPath(item,revision),{method:'PATCH',body:{preview_mode:target}});
      if(current()&&getSession()===owner)onPreviewChanged(result);
      if(active())notify('Link preview setting saved.');
    }catch(failure){
      failed=true;
      if(active()&&isUncertainWrite(failure)){
        const sameRevision=()=>current()&&getSession()===owner&&getSelected()?.revision_id===revision.revision_id;
        try{
          const refreshed=await onChanged();
          if(!sameRevision())return;
          if(refreshed===false){
            pendingReads.set(revision.revision_id,unknownChange);
            render();
            return;
          }
          if(getSelected().preview_mode===target)notify('Link preview setting saved.');
          else showVersionWarning(t(unknownChange));
          if(focus&&document.activeElement===document.body)root.querySelector('#viewer-version-preview-mode')?.focus();
        }catch(readFailure){
          if(!sameRevision())return;
          if(readFailure.status===401){error(readFailure);return;}
          pendingReads.set(revision.revision_id,unknownChange);
          render();
          if(focus)root.querySelector('[data-version-action="check-state"]')?.focus();
        }
      }else if(active()||failure.status===401&&current()&&getSession()===owner)error(failure);
    }finally{
      busy=false;
      if(control.isConnected){
        control.innerHTML=previewModeOptions(t,escape,getSelected().preview_mode,getPreviewDefault());
        control.disabled=false;
        actions.forEach(action=>{action.disabled=false;});
      }
      queueMicrotask(()=>{
        if(active()&&(failed||document.activeElement===document.body))(failed?alert:control).focus();
      });
    }
  });
  root.addEventListener('click',async event=>{
    const button=event.target.closest('[data-version-action]');if(!button||!root.contains(button)||!current()||busy)return;
    const action=button.dataset.versionAction;
    try{
      if(action==='check-state')await checkVersionState();
      else if(action==='copy')await copy(getSelected().version_url);
      else if(!pendingReads.has(getSelected()?.revision_id))confirm(action==='share');
    }
    catch(failure){error(failure);}
  });
  return {render,close};
}
