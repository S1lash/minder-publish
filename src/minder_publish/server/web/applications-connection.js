import {describeError, isUncertainWrite} from './feedback.js';

export function mountApplicationConnection({root, api, t, escape, date, current, onError, renderManagement}) {
  const text=(key,values)=>escape(t(key,values));
  let draftDevices;
  let draftAccessFailed=false;
  const pendingIntake=new Set();
  const intakeFeedback=new Map();

  function draftAccess(item) {
    const device=draftDevices?.get(item.id);
    if(item.revoked_at || item.scope!=='materials:manage')return {status:'',action:''};
    const feedback=intakeFeedback.get(item.id);
    const notice=feedback?`<p class="callout" data-feedback="${feedback.kind}" role="${feedback.kind==='error'?'alert':'status'}">${escape(feedback.message)}</p>`:'';
    if(!device)return {status:notice,action:''};
    const active=device.intake_until>Date.now()/1000;
    const status=active?text('App drafts allowed until {date}',{date:date(new Date(device.intake_until*1000))}):text('App draft intake closed');
    const label=feedback?.check?'Check status':active?'Close app draft intake':'Allow app drafts';
    const action=`<button type="button" data-connection-control="intake-${escape(item.id)}" data-connection-intake="${escape(item.id)}" data-intake-active="${active}" aria-label="${text(label)}: ${escape(item.name)}"${pendingIntake.has(item.id)?' aria-disabled="true"':''}>${text(label)}</button>`;
    return {status:`${feedback?.check || feedback?.kind==='status'?'':`<p>${status}</p>`}${notice}`,action};
  }

  function updateManagement() {
    if(!current())return;
    const section=root.querySelector('.connection-management');
    if(!section)return;
    const focused=root.ownerDocument?.activeElement;
    const control=section.contains(focused)?focused.dataset.connectionControl:undefined;
    renderManagement(section);
    if(!control)return;
    const next=Array.from(section.querySelectorAll('[data-connection-control]'))
      .find(button=>button.dataset.connectionControl===control);
    (next||section.querySelector('[data-connection-create-token]'))?.focus({preventScroll:true});
  }

  async function loadDraftAccess(trigger) {
    if(trigger?.getAttribute('aria-disabled')==='true')return;
    trigger?.setAttribute('aria-disabled','true');
    try {
      const devices=await readDraftDevices();
      if(!current())return;
      draftDevices=devices;
      draftAccessFailed=false;
    }catch(error) {
      if(!current())return;
      if(error.status===401){onError(error);return;}
      draftAccessFailed=true;
    }
    updateManagement();
  }

  async function readDraftDevices() {
    const catalog=await api('/apps');
    if(!Array.isArray(catalog?.cli_devices))throw new Error('Invalid application catalog response');
    return new Map(catalog.cli_devices.map(device=>[device.id,device]));
  }

  async function verifyIntake(id, enabled) {
    intakeFeedback.set(id,{message:t('Checking app draft access…'),kind:'status'});
    updateManagement();
    try {
      const devices=await readDraftDevices();
      if(!current())return;
      const device=devices.get(id);
      if(device)draftDevices.set(id,device);
      else draftDevices.delete(id);
      if(Boolean(device?.intake_until>Date.now()/1000)===enabled && device)intakeFeedback.delete(id);
      else intakeFeedback.set(id,{message:t('Review the current app draft access before trying again.'),kind:'warning'});
    } catch(error) {
      if(!current())return;
      if(error.status===401){onError(error);return;}
      intakeFeedback.set(id,{message:t('Could not confirm app draft access. Check its status before trying again.'),kind:'warning',check:{enabled}});
    }
  }

  async function changeIntake(trigger) {
    const id=trigger.dataset.connectionIntake;
    const device=draftDevices?.get(id);
    if(!device||pendingIntake.has(id))return;
    const check=intakeFeedback.get(id)?.check;
    const enable=trigger.dataset.intakeActive!=='true';
    pendingIntake.add(id);
    trigger.setAttribute('aria-disabled','true');
    try {
      if(check){await verifyIntake(id,check.enabled);return;}
      const result=await api(`/apps/intake/${encodeURIComponent(id)}`,enable?{method:'PUT',body:{}}:{method:'DELETE'});
      if(!current())return;
      if(result?.id!==id || !(result.intake_until===null || Number.isFinite(result.intake_until)))throw new Error('Invalid app draft access receipt');
      draftDevices.set(id,{...device,intake_until:result.intake_until});
      intakeFeedback.delete(id);
    }catch(error) {
      if(!current())return;
      if(error.status===401){onError(error);return;}
      if(isUncertainWrite(error))await verifyIntake(id,enable);
      else intakeFeedback.set(id,{message:describeError(error,t,{fallback:'Could not change app draft access.'}),kind:'error'});
    }finally {
      pendingIntake.delete(id);
      updateManagement();
    }
  }


  function state() {
    if(draftAccessFailed)return `<span class="connection-section-feedback"><span class="callout" role="alert" data-feedback="error">${text('Application draft access is unavailable.')}</span><button type="button" data-connection-control="retry-drafts" data-connection-retry-drafts>${text('Retry')}</button></span>`;
    return draftDevices?'':`<p class="connection-muted" role="status">${text('Loading…')}</p>`;
  }

  return {
    row: draftAccess,
    load: loadDraftAccess,
    state,
    description: () => `<p class="connection-muted">${text('Allow a device to submit application drafts for your review. Access expires automatically.')}</p>`,
    async handle(trigger) {
      if(trigger.dataset.connectionIntake){await changeIntake(trigger);return true;}
      if(trigger.hasAttribute('data-connection-retry-drafts')){await loadDraftAccess(trigger);return true;}
      return false;
    },
  };
}
