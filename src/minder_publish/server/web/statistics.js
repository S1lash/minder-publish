/* Owner-only aggregates. No visitor identifiers or collection notices are rendered. */
import {clearFeedback, describeError, isUncertainWrite, showFeedback} from './feedback.js';

const mountedPanels = new WeakMap();
const statisticsCopy = {
  material: {
    paused: 'Collection is paused for this material. Existing counts are retained.',
    owner: 'Counts your signed-in openings, including previews, history and clean view. Guest access checks are excluded. Earlier owner openings are unavailable.',
    guest: 'Counts accepted guest openings through the shared link, not unique people or completed reading. Your signed-in openings and guest access checks are excluded.',
    clear: 'Delete all guest, owner and earlier opening counts for this material? This cannot be undone.',
  },
  application: {
    paused: 'Collection is paused for this application. Existing counts are retained.',
    owner: 'Counts successful openings of the application after you sign in. Reloads and navigation inside the application are excluded.',
    guest: 'Counts successful guest openings of the application through a shared link. Reloads and navigation inside the application are excluded.',
    clear: 'Delete all guest and owner opening counts for this application? This cannot be undone.',
  },
};

export function openingCount(value) {
  return Number.isFinite(value) ? new Intl.NumberFormat(document.documentElement.lang).format(value) : '—';
}

function openingBadgeContent({guests, owner}, t) {
  const total = openingCount(guests + owner);
  return {total, label: `${t('Opening statistics')} · ${total}`,
    breakdown: `${t('Guests')} ${openingCount(guests)} · ${t('You')} ${openingCount(owner)}`};
}

export function updateOpeningBadge(button, openings, t) {
  const {total, label, breakdown} = openingBadgeContent(openings, t);
  button.querySelector('strong').textContent = total;
  button.setAttribute('aria-label', label);
  button.dataset.tooltip = breakdown;
}

export function openingBadge(openings, {t, escape, icon}) {
  const {total, label, breakdown} = openingBadgeContent(openings, t);
  return `<button type="button" class="material-statistics" aria-label="${escape(label)}" data-tooltip="${escape(breakdown)}" data-tooltip-toggle>${icon('preview')}<strong>${total}</strong></button>`;
}

export function openingSummary({headingId, guests, owner, subtitle, history = false, t, escape}) {
  const title = escape(t('Opening statistics'));
  const description = escape(subtitle ?? t('Total since collection started'));
  const audiences = [['guest', 'Guests', guests], ['owner', 'You', owner]];
  const counts = audiences.map(([audience, name, value]) => `
    <div class="material-opening-count"><span>${escape(t(name))}</span><strong data-opening-count="${audience}">${openingCount(value)}</strong></div>`).join('');
  return `<section class="material-opening-summary" aria-labelledby="${escape(headingId)}">
    <div class="material-opening-heading"><h3 id="${escape(headingId)}">${title}</h3><p class="subtext">${description}</p></div>
    <div class="material-opening-counts">${counts}</div>
    ${history ? `<button type="button" data-open-material-statistics>${escape(t('View opening history'))}</button>` : ''}
  </section>`;
}

export async function mountStatistics({root, id, kind = 'material', api, t, escape, date, isCurrent = () => true, onError, onUpdate, lazy = false}) {
  const mount = {};
  mountedPanels.set(root, mount);
  const active = () => mountedPanels.get(root) === mount && root.isConnected && isCurrent();
  const application = kind === 'application';
  const copy = statisticsCopy[kind];
  const resource = `/${application ? 'apps' : 'publications'}/${encodeURIComponent(id)}`;
  const endpoint = `${resource}/statistics`;
  const policyEndpoint = application ? endpoint : resource;
  let selectedAudience = 'both';
  let generation = 0, selectedDays = 30, cachedDays = 30, cached = null, pending = null;
  let lastRefresh, feedback, policyWrite;
  let clearDialog;
  const label = key => escape(t(key));
  const feedbackControls = () => `<div data-statistics-feedback>
    <p data-statistics-error class="callout" hidden></p>
    <button type="button" data-statistics-retry hidden>${label('Retry')}</button>
    </div>`;

  function renderFeedback() {
    const position = feedback?.atPolicy ? '.statistics-actions' : '.viewer-section-head';
    const anchor = root.querySelector(position);
    const container = root.querySelector('[data-statistics-feedback]');
    if (anchor && feedback?.atPolicy && container.nextElementSibling !== anchor) anchor.before(container);
    if (anchor && !feedback?.atPolicy && container.previousElementSibling !== anchor) anchor.after(container);
    const output = root.querySelector('[data-statistics-error]');
    const retry = root.querySelector('[data-statistics-retry]');
    if (!feedback) clearFeedback(output);
    else showFeedback(output, feedback.message, {
      kind: feedback.kind, dismissible:!feedback.retry && feedback.kind!=='status',
      onDismiss:()=>{feedback=undefined;},
    });
    retry.hidden = !feedback?.retry;
    retry.removeAttribute('aria-disabled');
    if (feedback?.retry) retry.textContent = t(feedback.retry);
  }

  function bindFeedback() {
    const retry = root.querySelector('[data-statistics-retry]');
    retry.addEventListener('click', () => {
      if (retry.getAttribute('aria-disabled') !== 'true') void load();
    });
    renderFeedback();
  }

  function report(message, {kind = 'error', retry, atPolicy = false} = {}) {
    feedback = {message, kind, retry, atPolicy};
    renderFeedback();
  }

  function chart(visible, number) {
    const dates = [...new Set(visible.flatMap(({series}) => (series.daily ?? []).map(item => item.day)))].sort();
    if (!dates.length) return '';
    const readings = visible.map(({audience,title,series}) => ({
      audience, title, days: new Map((series.daily ?? []).map(item => [item.day,item.opens])),
    }));
    const maximum = Math.max(1, ...readings.flatMap(({days}) => [...days.values()].filter(Number.isFinite)));
    const paths = readings.map(({audience,days}) => {
      let drawing = false;
      const points = [];
      dates.forEach((day,index) => {
        const count = days.get(day);
        if (!Number.isFinite(count)) { drawing = false; return; }
        const x = dates.length === 1 ? 300 : 4 + 592 * index / (dates.length - 1);
        const y = 110 - Math.max(0, count) * 100 / maximum;
        points.push(`${drawing?'L':'M'}${x.toFixed(2)} ${y.toFixed(2)}${drawing?'':'h.01'}`);
        drawing = true;
      });
      return `<path data-statistics-series="${audience}" d="${points.join(' ')}"/>`;
    }).join('');
    const chartLabel = visible.length === 2 ? 'Daily openings, UTC' : visible[0].audience === 'owner' ? 'Your daily openings, UTC' : 'Daily guest openings, UTC';
    const legend = readings.map(({audience,title}) => `<span><i class="statistics-key" data-series="${audience}" aria-hidden="true"></i>${label(title)}</span>`).join('');
    const cell = (reading,day) => {
      const count = reading.days.get(day);
      return Number.isFinite(count) ? number(count) : label('Not collected');
    };
    const dayCells = dates.map(day => `<tr><th scope="row">${escape(day)}</th>${readings.map(reading => `<td>${cell(reading,day)}</td>`).join('')}</tr>`).join('');
    return `<figure class="statistics-figure">
      <div class="statistics-legend">${legend}</div>
      <div class="statistics-plot">
        <div class="statistics-scale" aria-hidden="true"><span>${number(maximum)}</span><span>${number(0)}</span></div>
        <svg viewBox="0 0 600 120" preserveAspectRatio="none" role="img" aria-label="${label(chartLabel)}">
          <path class="statistics-grid" d="M0 10h600M0 60h600M0 110h600"/>
          ${paths}
        </svg>
      </div>
      <figcaption class="statistics-caption"><span>${escape(dates[0])}</span><span>UTC</span><span>${escape(dates.at(-1))}</span></figcaption>
    </figure>
    <details class="statistics-data"><summary>${label('Daily counts')}</summary>
      <table class="statistics-table"><thead><tr><th scope="col">${label('Date')} · UTC</th>${readings.map(({title}) => `<th scope="col">${label(title)}</th>`).join('')}</tr></thead><tbody>${dayCells}</tbody></table>
    </details>`;
  }

  function audienceDetails({audience,title,series}, number) {
    const owner = audience === 'owner';
    const lastOpened = series.last_opened ? date(series.last_opened) : t(series.total ? 'Not collected' : 'No openings yet');
    return `<div class="statistics-audience-detail">
      <h3>${label(title)}</h3>
      <p class="statistics-summary">${label('Total since collection started')}: ${number(series.total)}<br>
      ${label(owner?'Your last opening':'Last guest opening')}: ${escape(lastOpened)}
      ${series.started_at?`<br>${label('Collection started')}: ${escape(date(series.started_at))}`:''}</p>
      ${!series.enabled?`<p class="callout">${label(copy.paused)}</p>`:''}
      ${series.incomplete?`<p class="callout warning">${label('Some daily history is unavailable. The total still includes those openings.')}</p>`:''}
      ${!owner&&series.legacy_total?`<p class="statistics-summary">${label('Earlier counter')}: ${number(series.legacy_total)}. ${label('Earlier counts may include owner checks and failed openings.')}</p>`:''}
      ${owner&&series.collection_interrupted?`<p class="callout warning">${label('Owner collection may have gaps while an older release was running.')}</p>`:''}
      <p class="statistics-summary">${label(owner ? copy.owner : copy.guest)}</p>
    </div>`;
  }

  function render(value = cached, days = cachedDays) {
    if (!active() || !value) return;
    const audiences = [
      {audience:'guest', title:'Guests', series:value},
      {audience:'owner', title:'You', series:value.owner},
    ].filter(({series}) => series);
    const visible = selectedAudience === 'both' ? audiences : audiences.filter(({audience}) => audience === selectedAudience);
    const number = amount => new Intl.NumberFormat(document.documentElement.lang).format(Number(amount) || 0);
    const focus = document.activeElement?.dataset;
    const focusSelector = focus?.statisticsAudience ? `[data-statistics-audience="${focus.statisticsAudience}"]` :
      focus?.statisticsDays ? `[data-statistics-days="${focus.statisticsDays}"]` :
      focus?.statisticsEnabled ? `[data-statistics-enabled="${focus.statisticsEnabled}"]` :
      focus?.statisticsRetry !== undefined ? '.viewer-section-head h2' :
      focus?.statisticsClear !== undefined ? '[data-statistics-clear]' : null;
    const restoreFocus = focusSelector && root.contains(document.activeElement);

    root.innerHTML = `<div class="viewer-section-head"><h2 tabindex="-1">${label('Opening statistics')}</h2></div>
      ${feedbackControls()}
      <div class="statistics-periods" role="group" aria-label="${label('Audience')}">
        ${[['both','Both audiences'],...audiences.map(({audience,title})=>[audience,title])].map(([audience,title])=>`<button type="button" data-statistics-audience="${audience}" aria-pressed="${selectedAudience===audience}">${label(title)}</button>`).join('')}
      </div>
      <div class="statistics-periods" role="group" aria-label="${label('Period')}">
        ${[7,30,90].map(period=>`<button type="button" data-statistics-days="${period}" aria-pressed="${days===period}">${escape(t('{days} days',{days:period}))}</button>`).join('')}
      </div>
      <p class="statistics-period-label">${label('openings in this period')}</p>
      <div class="statistics-totals">
        ${visible.map(({title,series}) => `<div><span>${label(title)}</span><strong>${number(series.period_total)}</strong></div>`).join('')}
      </div>
      ${chart(visible,number)}
      <div class="statistics-audience-details">${visible.map(series => audienceDetails(series,number)).join('')}</div>
      <div class="statistics-actions">
        ${visible.map(({audience,series}) => `<label class="checkbox-label"><input type="checkbox" data-statistics-enabled="${audience}" ${series.enabled?'checked':''}${policyWrite?' disabled':''}><span>${label(audience==='owner'?'Count my openings':'Count guest openings')}</span></label>`).join('')}
        <button type="button" class="danger" data-statistics-clear>${label('Clear all statistics')}</button>
      </div>`;

    bindFeedback();
    root.querySelectorAll('[data-statistics-audience]').forEach(button => button.addEventListener('click', () => {
      selectedAudience = button.dataset.statisticsAudience;
      render();
    }));
    root.querySelectorAll('[data-statistics-days]').forEach(button => button.addEventListener('click', () => load(Number(button.dataset.statisticsDays))));
    root.querySelectorAll('[data-statistics-enabled]').forEach(control => control.addEventListener('change', () => savePolicy(control)));
    if (restoreFocus) root.querySelector(focusSelector)?.focus();
    root.querySelector('[data-statistics-clear]').addEventListener('click', event => {
      const trigger = event.currentTarget;
      const modal=document.createElement('dialog');modal.className='dialog';modal.setAttribute('aria-label',t('Clear all statistics'));
      clearDialog = modal;
      modal.innerHTML=`<div class="dialog-body"><h2>${label('Clear all statistics')}</h2><p>${label(copy.clear)}</p><p class="callout" hidden></p></div><footer class="dialog-actions"><button type="button" data-cancel>${label('Cancel')}</button><button type="button" class="danger" data-confirm>${label('Clear all statistics')}</button></footer>`;
      const dismiss = () => {
        if (clearDialog === modal) closeClearDialog();
        if (active()) (trigger.isConnected ? trigger : root.querySelector('[data-statistics-clear]'))?.focus();
      };
      const cancel = modal.querySelector('[data-cancel]');
      cancel.addEventListener('click',dismiss);
      modal.addEventListener('cancel',event=>{event.preventDefault();if (!cancel.disabled) dismiss();});
      let checkClear = false;
      modal.querySelector('[data-confirm]').addEventListener('click',async event=>{
        const button = event.currentTarget;
        const output = modal.querySelector('.callout');
        button.disabled = cancel.disabled = true;
        try {
          if (!active()) return dismiss();
          if (checkClear) {
            const current = await load(selectedDays, {force:true, quiet:true});
            if (!active()) return dismiss();
            if (current) {
              dismiss();
              report(t('Statistics are up to date. The earlier clear request could not be confirmed.'), {kind:'warning'});
            }
            return;
          }
          await api(endpoint, {method:'DELETE'});
          dismiss();
          if (active()) await load(selectedDays, {force:true});
        } catch (error) {
          if (!active()) return dismiss();
          if (error.status === 401) { dismiss(); onError(error); return; }
          if (isUncertainWrite(error)) {
            checkClear = true;
            button.classList.remove('danger');
            button.textContent = t('Check status');
            showFeedback(output, t('Could not confirm whether statistics were cleared. Check the current statistics before clearing again.'), {kind:'warning'});
          } else {
            showFeedback(output, describeError(error,t,{fallback:'Could not clear statistics.'}),
              {dismissible:true,returnFocus:button});
          }
        } finally {
          button.disabled = cancel.disabled = false;
        }
      });
      document.body.append(modal);modal.showModal();
    });
    document.dispatchEvent(new Event('publish:formchange'));
  }
  function closeClearDialog() {
    if (!clearDialog) return;
    clearDialog.close();
    clearDialog.remove();
    clearDialog = undefined;
  }

  async function savePolicy(input) {
    if (!active() || policyWrite) return;
    const audience = input.dataset.statisticsEnabled;
    const owner = audience === 'owner';
    const policy = owner ? 'owner_counts' : 'guest_counts';
    const enabled = input.checked;
    const focused = input === document.activeElement;
    policyWrite = {audience, enabled};
    root.querySelectorAll('[data-statistics-enabled]').forEach(control => { control.disabled = true; });
    try {
      await api(policyEndpoint, {method:'PATCH', body:{[policy]:enabled}});
      if (!active()) return;
      policyWrite = null;
      feedback = null;
      cached = owner ? {...cached,owner:{...cached.owner,enabled}} : {...cached,enabled};
      render();
      await load(selectedDays,{force:true});
    } catch(error) {
      if (!active()) return;
      if (error.status === 401) { onError(error); return; }
      if (isUncertainWrite(error)) {
        policyWrite.checking = true;
        report(t('Checking whether the statistics setting was saved…'), {kind:'status',atPolicy:true});
        await load(selectedDays,{force:true});
      } else {
        policyWrite = null;
        feedback = {message:describeError(error,t,{fallback:'Could not save the statistics setting.'}),kind:'error',atPolicy:true};
        render();
      }
    } finally {
      if (focused && active() && document.activeElement === document.body && !policyWrite) {
        root.querySelector(`[data-statistics-enabled="${audience}"]`)?.focus();
      }
    }
  }

  function readFailure(error, quiet) {
    if (error.status === 401) { onError(error); return; }
    if (quiet) return;
    if (!cached && !root.querySelector('[data-statistics-retry]')) {
      root.innerHTML = feedbackControls();
      bindFeedback();
    }
    if (policyWrite?.checking) {
      report(t('Could not confirm the statistics setting. Check its status before trying again.'), {kind:'warning',retry:'Check status',atPolicy:true});
    } else if (cached) {
      report(t('Could not refresh statistics. Showing data from {date}.',{date:date(lastRefresh)}), {kind:'warning',retry:'Retry'});
    } else {
      report(describeError(error,t,{fallback:'Could not load statistics.'}), {retry:'Retry'});
    }
  }

  function load(days = selectedDays, {force = false, quiet = false} = {}) {
    if (!active()) return Promise.resolve();
    if (!force && pending?.days === days) return pending.promise;
    selectedDays = days;
    const request = ++generation;
    const retry = root.querySelector('[data-statistics-retry]');
    if (retry?.isConnected && !retry.hidden) {
      retry.setAttribute('aria-disabled', 'true');
      retry.textContent = t('Loading…');
    }
    root.setAttribute('aria-busy','true');
    const operation = {days};
    operation.promise = (async () => {
      try {
        const value = await api(`${endpoint}?days=${days}`);
        if (!active() || request !== generation) return;
        feedback = null;
        if (policyWrite?.checking) {
          const current = (policyWrite.audience === 'owner' ? value.owner : value)?.enabled;
          if (current !== policyWrite.enabled) {
            feedback = {message:t('The current statistics setting is shown below.'),kind:'warning',atPolicy:true};
          }
          policyWrite = null;
        }
        cached = value;cachedDays = days;lastRefresh = new Date();
        onUpdate?.(value);
        render(value, days);
        return value;
      } catch(error) {if (active() && request===generation) readFailure(error, quiet);}
      finally {
        if(pending===operation)pending=null;
        if(active()&&request===generation)root.removeAttribute('aria-busy');
      }
    })();
    pending = operation;
    return operation.promise;
  }
  if (!lazy) await load();
  return {
    render: () => render(),
    refresh: () => load(),
    dispose() {
      if (mountedPanels.get(root) === mount) mountedPanels.delete(root);
      closeClearDialog();
      root.removeAttribute('aria-busy');
    },
  };
}
