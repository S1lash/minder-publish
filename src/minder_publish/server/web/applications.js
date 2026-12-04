import {FeedbackError, showFeedback, clearFeedback, isUncertainWrite} from './feedback.js';
import {accessFields, expiryDurationSeconds, expiryFields} from './access-fields.js';
import {mountPasswordEditors, clearPasswordEditors} from './password-editor.js';
import {copyResolvedLink} from './link-copy.js';
import {mountDetailTabs} from './detail-tabs.js';
import {addressURL, applicationAddressEndpoint} from './publication-link.js';
import {overviewFields, overviewLink} from './publication-overview.js';
import {mountStatistics, openingBadge, openingCount, openingSummary, updateOpeningBadge} from './statistics.js';

const capacityMessages = {
  slots: 'The limit is {limit} running at a time. Stop a running application to start another.',
  cpu_millis: 'There is not enough CPU for this application ({limit} millicores total). Stop a running application to free CPU.',
  memory_mib: 'There is not enough memory for this application ({limit} MiB total). Stop a running application to free memory.',
  storage_mib: 'There is not enough persistent storage ({limit} MiB total). Review storage in Usage or ask the operator to increase capacity.',
};
const startFailure = 'The runner could not start the application. Try again or ask the operator to check the runner.';
const readinessFailure = 'The application did not become ready. Check the build and its health endpoint before trying again.';
const runnerFailure = 'Publish could not reach the application runner. Try again shortly. If this continues, contact the operator.';
const staleRelease = 'The application or build changed. Review the current release and try again.';
const missingBuild = 'This build is no longer available. Upload it again before starting the application.';
const uploadTimeout = 'The build upload could not be confirmed. Retry with the same archive.';
const archiveRejected = 'The runner rejected this build archive. Export a compatible container image as a .tar archive and try again.';
const applicationErrors = {
  app_runtime_capacity: 'There is not enough capacity for this application. Open Usage to check the limits.',
  app_catalog_capacity: 'The runner’s application catalog is full. Ask the operator to review capacity.',
  app_build_unavailable: missingBuild,
  app_revision_not_found: missingBuild,
  app_build_rejected: archiveRejected,
  invalid_app_image_digest: archiveRejected,
  app_build_catalog_capacity: 'The build catalog is full. Ask the operator to review retained builds.',
  app_build_storage_capacity: 'There is not enough space to store this build. Ask the operator to free build storage or increase capacity.',
  app_runtime_conflict: staleRelease,
  app_launch_superseded: staleRelease,
  app_revision_stale: staleRelease,
  app_deployment_stale: staleRelease,
  app_build_conflict: staleRelease,
  app_request_conflict: 'This request conflicts with an earlier attempt. Review the current draft or release before trying again.',
  app_runtime_start_failed: startFailure,
  app_health_check_failed: readinessFailure,
  app_gateway_probe_failed: readinessFailure,
  start_failed: startFailure,
  launch_timeout: startFailure,
  app_runtime_stop_failed: 'Publish could not confirm that the application stopped. If it is still stopping, use Retry stop.',
  app_runner_unavailable: runnerFailure,
  app_upload_unavailable: runnerFailure,
  app_runner_receipt_invalid: 'Publish could not confirm the result from the runner. Check the application’s status before trying again.',
  app_transition_pending: 'The application is already starting, updating or stopping. Wait for it to finish, then try again.',
  app_catalog_full: 'The application catalog is full. Wait for an unused draft to expire or ask the operator to review the limit.',
  app_revision_history_full: 'The build history for this application is full. Ask the operator to review retained builds.',
  app_draft_inactive: 'This draft is no longer active. Select an active draft or start a new one.',
  app_draft_not_found: 'This draft is no longer active. Select an active draft or start a new one.',
  app_draft_history_full: 'Too many drafts have been created recently. Wait for unused drafts to expire before creating another.',
  app_connection_inactive: 'This device connection is no longer active. Review it in Connection.',
  app_upload_busy: 'Another build is being uploaded. Wait for that upload to finish, then try again.',
  app_upload_timeout: uploadTimeout,
  app_upload_size_mismatch: uploadTimeout,
  app_access_changed: 'Access settings changed. Review the saved settings before trying again.',
  invalid_app_resource: 'A resource value is outside the allowed range. Check the CPU, memory and storage fields.',
  publication_exists: 'This short link is already in use. Choose another name.',
  invalid_app_expiry: 'Choose a valid access expiry.',
  external_expiry_required: 'Choose an explicit expiry when sharing a private material.',
  password_required: 'Enter a password for this link.',
  invalid_password: 'Enter a valid link password.',
};
const operationStatus = {start: 'Starting application…', update: 'Applying update…', stop: 'Stopping application…'};

function expiryTimestamp(amount, unit) {
  return Math.floor(Date.now() / 1000) + Math.max(1, Math.round(expiryDurationSeconds(amount, unit)));
}

export function mountApplications({root, api, icon, t, escape, date, translateStatic, notify, showManualCopy, errorMessage, onError, publicationLink, confirmAction, stageButton, getSession, limits, layout = 'list', onUsageSnapshot, onViewRunning}) {
  const lifetime = new AbortController();
  const {signal} = lifetime;
  const form = root.querySelector('#app-image');
  const makeField = (name, label, control, help = '') => `<div class="form-field"><label for="${escape(name)}">${escape(t(label))}</label>${control}${help ? `<small>${escape(t(help))}</small>` : ''}</div>`;
  const makeSelect = (name, choices, value) => `<select id="${escape(name)}" name="${escape(name)}">${choices.map(([id, label]) => `<option value="${escape(id)}" ${id === value ? 'selected' : ''}>${escape(t(label))}</option>`).join('')}</select>`;
  const sharedAccess = (prefix, access, hasPassword, hint, passwordHelp) => accessFields({prefix, access, hasPassword, hint, hintLimit: limits.password_hint_characters, field: makeField, select: makeSelect, t, escape, copyIcon: icon('copy'), passwordHelp, passwordLabel: 'Password', passwordMaxLength: 1024});
  root.querySelector('#app-create-access').innerHTML = sharedAccess('app-create-', 'private', false, '', 'A link password is separate from your owner password.');
  root.querySelector('#app-expiry').innerHTML = expiryFields({mode: 'hours', prefix: 'app-create-', field: makeField, select: makeSelect, escape});
  const chooseApp = form.elements.app;
  const status = root.querySelector('#apps-status');
  const errors = root.querySelector('#apps-error');
  const catalogError = root.querySelector('#apps-catalog-error');
  const deletionStatus = root.querySelector('#app-deletions');
  const deletionList = deletionStatus.querySelector('ul');
  const list = root.querySelector('#apps-list');
  const stageNew = stageButton;
  const count = root.querySelector('#apps-count');
  const stageDialog = root.querySelector('#app-stage-dialog');
  const stageErrors = root.querySelector('#app-stage-error');
  const stageStatus = root.querySelector('#app-stage-status');
  const formSubmit = root.querySelector('[form="app-image"]');
  const details = root.querySelector('#app-details-dialog');
  const detailsStatus = root.querySelector('#app-details-status');
  const detailsErrors = root.querySelector('#app-details-error');
  const detailTitle = root.querySelector('#app-details-heading');
  const detailClose = details.querySelector('[data-app-close]');
  const detailSave = details.querySelector('[data-app-save]');
  const saveFeedback = details.querySelector('.apps-save-feedback');
  const tabs = [...details.querySelectorAll('[role="tab"]')];
  const panes = Object.fromEntries(tabs.map(tab => [
    tab.id.replace('app-tab-', ''), document.getElementById(tab.getAttribute('aria-controls')),
  ]));
  let statistics;
  const detailTabs = mountDetailTabs({root: details, onSelect: tab => {
    syncDetailSave();
    if (tab.id === 'app-tab-statistics') void statistics?.then(panel => panel.refresh());
  }});
  let selectedApp;
  let detailTrigger;
  let editLinkButton;
  let query = '';
  let linkFilter = ['active', 'paused'];
  let runtimeFilter = [];
  list.classList.toggle('list', layout !== 'grid');
  list.classList.toggle('grid', layout === 'grid');
  const pendingActions = new Set();
  const rowFeedback = new Map();
  const statusOwners = new WeakMap();
  let items = [];
  let drafts = [];
  let deletions = [];
  let devices = [];
  let draftAttempt;
  let imageAttempt;
  let profiles;
  let uploadLimit;
  let stageTrigger;
  let lockedApp;
  let stageEpoch = 0, detailEpoch = 0;
  let linkEdits = 0;
  let refreshSequence = 0;
  const resources = ['cpu_millis', 'memory_mib', 'storage_mib'];
  const linkFields = ['link', 'access', 'password', 'password_hint', 'expiry', 'expiry_days', 'expiry_hours'];
  const accessLabels = {private: 'Only me', password: 'Password-protected', link: 'Anyone with the link'};
  const runtimeLabels = {ready: 'Ready to start', running: 'Running', stopped: 'Stopped', starting: 'Starting', replacing: 'Replacing', draining: 'Stopping', unverified: 'Current status unavailable'};
  const detailOptions = {errorTarget: detailsErrors, statusTarget: detailsStatus, refreshOnError: true};
  const runtimeOptions = {refreshOnError: true};

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
  }

  function requestId() {
    return crypto.randomUUID().replaceAll('-', '');
  }

  function applicationError(error, operation) {
    const {field, limit} = error.problem || {};
    if (error.code === 'app_runtime_capacity' && Object.hasOwn(capacityMessages, field)) {
      if (Number.isSafeInteger(limit) && limit >= 0) return t(capacityMessages[field], {limit: formatNumber(limit)});
      if (field === 'storage_mib') return t('There is not enough persistent storage. Review storage in Usage or ask the operator to increase capacity.');
    }
    if (error.code === 'app_image_size_limit' || (operation === 'upload' && error.status === 413)) {
      const maxMiB = Math.floor((Number.isSafeInteger(limit) && limit > 0 ? limit : uploadLimit) / 1024 ** 2);
      if (maxMiB > 0) return t('Choose a build archive up to {value} MiB.', {value: formatNumber(maxMiB)});
      return t('Choose a smaller build archive and try again.');
    }
    if (Object.hasOwn(applicationErrors, error.code)) return t(applicationErrors[error.code]);
    if (error instanceof TypeError || error.status >= 500 || error.status === 408) {
      if (operation === 'upload') return t(uploadTimeout);
      if (Object.hasOwn(operationStatus, operation)) {
        return t('Could not confirm the application’s state. Check its status before trying again.');
      }
    }
    if (error.status === 404) return t('This application or build is no longer available. Refresh the catalog and choose again.');
    if (error.status === 409) return t(staleRelease);
    if (error.status && ![401, 403, 429].includes(error.status)) {
      return t('Could not complete the request. Review the application and try again.');
    }
    return errorMessage(error);
  }

  function showApplicationError(target, error, {operation, name} = {}) {
    const message = applicationError(error, operation);
    const showName = name && error.code !== 'app_runtime_capacity';
    const needsRecovery = error.code === 'app_runtime_stop_failed' ||
      operation === 'upload' && (
        ['app_upload_timeout', 'app_upload_unavailable', 'app_runner_receipt_invalid'].includes(error.code) ||
        isUncertainWrite(error) && !Object.hasOwn(applicationErrors, error.code));
    showFeedback(target, showName ? t('{name} · {message}', {name, message}) : message, {
      kind: error.code === 'app_runtime_capacity' ? 'warning' : 'error', scroll: true,
      dismissible: !needsRecovery,
    });
    onError(error);
  }

  function runtimeConfirmed(item, operation, revision) {
    if (operation === 'stop') return item?.state === 'stopped';
    return item?.state === 'running' && !item.runtime_unverified && item.current?.id === revision;
  }

  function addRowFeedback(card, item, feedback) {
    const {error, operation, revision, uncertain} = feedback;
    const output = element('div');
    output.id = 'app-action-feedback-' + item.id;
    output.className = 'callout apps-row-feedback';
    const message = uncertain
      ? t('Could not confirm the application’s state. Check its status before trying again.')
      : applicationError(error, operation);
    const primary = card.querySelector('.apps-primary');
    showFeedback(output, message, {
      kind: uncertain || error.code === 'app_runtime_capacity' ? 'warning' : 'error',
      dismissible: !uncertain && error.code !== 'app_runtime_stop_failed',
      returnFocus: primary || card.querySelector('.apps-more'),
      onDismiss: () => {
        rowFeedback.delete(item.id);
        primary?.removeAttribute('aria-describedby');
        output.remove();
      },
    });
    if (uncertain) {
      const check = localAction('Check current state', async button => {
        button.disabled = true;
        try {
          await refresh({beforeRender: () => {
            if (runtimeConfirmed(items.find(candidate => candidate.id === item.id), operation, revision)) {
              rowFeedback.delete(item.id);
              notify('Applications updated.');
            }
          }});
        } finally {
          const row = root.querySelector(`[data-app-row="${CSS.escape(item.id)}"]`);
          (row?.querySelector('.apps-row-feedback button') || row?.querySelector('.apps-primary'))?.focus({preventScroll: true});
          button.disabled = false;
        }
      });
      output.append(check);
    } else if (error.code === 'app_runtime_capacity' && error.problem?.field === 'slots') {
      output.append(localAction('View running applications', onViewRunning));
    } else if (['app_runtime_start_failed', 'app_health_check_failed', 'app_gateway_probe_failed'].includes(error.code)) {
      output.append(localAction('Open releases', button => openDetails(item.id, button, 'releases')));
    }
    primary?.setAttribute('aria-describedby', output.id);
    card.append(output);
  }

  function renderFields() {
    const isNew = !lockedApp && !chooseApp.value;
    const access = form.elements.access.value;
    root.querySelector('#new-app-fields').hidden = !isNew;
    for (const field of ['name', 'link', 'access', ...resources]) form.elements[field].disabled = !isNew;
    form.elements.name.required = isNew;
    for (const field of resources) form.elements[field].required = isNew;
    root.querySelector('#app-create-access [data-password]').hidden = access !== 'password';
    form.elements.password.disabled = form.elements.password_hint.disabled = !isNew || access !== 'password';
    form.elements.password.required = isNew && access === 'password';
    root.querySelector('#app-expiry').hidden = access === 'private';
    const expiryEnabled = isNew && access !== 'private';
    form.elements.expiry.disabled = !expiryEnabled;
    for (const unit of ['days', 'hours']) {
      const visible = expiryEnabled && form.elements.expiry.value === unit;
      form.querySelector(`[data-expiry-${unit}]`).hidden = !visible;
      form.elements[`expiry_${unit}`].disabled = !visible;
    }
  }

  function loadProfile(profile) {
    profiles = profile;
    for (const field of resources) {
      const input = form.elements[field];
      input.min = profile.minimums[field];
      input.max = profile.maximums[field];
      input.defaultValue = profile.defaults[field];
    }
    const storage = form.elements.storage_mib;
    storage.title = t('Use 0 or at least {value} MiB.', {value: formatNumber(profile.minimum_volume_mib)});
  }

  function openStage(selection = '', trigger = stageNew) {
    if (stageDialog.open || !profiles || signal.aborted) return;
    stageTrigger = trigger;
    lockedApp = details.open && trigger?.closest('#app-details-dialog') ? selection : undefined;
    chooseApp.value = selection;
    chooseApp.disabled = Boolean(lockedApp);
    stageEpoch++;
    mountPasswordEditors({root: stageDialog, getSession, getDialogEpoch: () => stageEpoch, t, onError});
    renderFields();
    stageErrors.hidden = true;
    stageStatus.textContent = '';
    stageDialog.showModal();
  }

  async function run(button, label, task, {errorTarget = errors, statusTarget = status, refreshOnError = false, operation,
    revision, onSuccess = () => notify('Applications updated.')} = {}) {
    if (button.getAttribute('aria-disabled') === 'true') return;
    const context = button.closest('[data-app-row]');
    const inDetails = details.contains(button);
    const inStage = stageDialog.contains(button);
    const appId = context?.dataset.appRow || (inDetails ? selectedApp : undefined);
    const scope = appId || 'stage';
    const appName = items.find(item => item.id === appId)?.name;
    if (pendingActions.has(scope)) return;
    const restoreFocus = button === document.activeElement;
    const epoch = inDetails ? detailEpoch : stageEpoch;
    const sameSurface = () => inDetails ? details.open && detailEpoch === epoch :
      !inStage || stageDialog.open && stageEpoch === epoch;
    const statusOwner = {};
    pendingActions.add(scope);
    statusOwners.set(statusTarget, statusOwner);
    clearFeedback(errorTarget);
    if (context && rowFeedback.delete(appId)) {
      context.querySelector('.apps-primary')?.removeAttribute('aria-describedby');
      context.querySelector('.apps-row-feedback')?.remove();
    }
    statusTarget.textContent = t(label);
    button.setAttribute('aria-disabled', 'true');
    try {
      const result = await task();
      if (signal.aborted || !root.isConnected) return;
      onSuccess(result);
      await refresh();
    } catch (error) {
      if (signal.aborted || !root.isConnected) return;
      const uncertain = Object.hasOwn(operationStatus, operation) && isUncertainWrite(error)
        && (!Object.hasOwn(applicationErrors, error.code) || error.code === 'app_runner_unavailable'
          || error.code === 'app_runner_receipt_invalid');
      if (uncertain) await refresh();
      if (signal.aborted || !root.isConnected) return;
      const current = items.find(item => item.id === appId);
      if (uncertain && runtimeConfirmed(current, operation, revision)) {
        notify('Applications updated.');
      } else if (appId && error.status !== 401 && (context || !sameSurface())) {
        rowFeedback.set(appId, {error, operation, revision, uncertain});
        renderList();
      } else {
        const feedback = sameSurface() ? errorTarget : errors;
        if (uncertain && feedback !== errors) {
          showFeedback(feedback, t('Could not confirm the application’s state. Check its status before trying again.'), {kind: 'warning', scroll: true});
          feedback.append(localAction('Check current state', async check => {
            check.disabled = true;
            await refresh();
            if (!sameSurface()) return;
            if (runtimeConfirmed(items.find(item => item.id === appId), operation, revision)) {
              clearFeedback(feedback);
              notify('Applications updated.');
            } else check.disabled = false;
          }));
        } else {
          showApplicationError(feedback, error, {operation, name: feedback === errors ? appName : undefined});
        }
      }
      if (refreshOnError && !uncertain && !signal.aborted) await refresh();
    } finally {
      pendingActions.delete(scope);
      if (statusOwners.get(statusTarget) === statusOwner) {
        statusOwners.delete(statusTarget);
        if (sameSurface()) statusTarget.textContent = '';
      }
      button.removeAttribute('aria-disabled');
    }
    if (restoreFocus && sameSurface() && !button.isConnected &&
        (document.activeElement === document.body || document.activeElement === details)) {
      const surface = details.open ? details : root.querySelector(`[data-app-row="${CSS.escape(scope)}"]`);
      const equivalent = [...(surface?.querySelectorAll('[data-app-action]') || [])]
        .find(control => control.dataset.appAction === button.dataset.appAction && !control.closest('[hidden]'));
      const fallback = details.open ? details.querySelector('[aria-selected="true"]') : surface?.querySelector('.material-title, button');
      (equivalent || fallback || stageNew).focus({preventScroll: true});
    }
  }

  function action(label, onclick, options) {
    const button = element('button', t(label));
    button.type = 'button';
    button.dataset.appAction = label;
    button.addEventListener('click', () => run(button, operationStatus[options?.operation] || 'Updating applications…', onclick, options));
    return button;
  }

  function localAction(label, onclick) {
    const button = element('button', t(label));
    button.type = 'button';
    button.dataset.appAction = label;
    button.addEventListener('click', () => onclick(button));
    return button;
  }

  function field(label, input, appId) {
    const wrapper = element('label');
    const caption = element('span', t(label));
    caption.id = `app-${appId}-${input.name}-label`;
    input.setAttribute('aria-labelledby', caption.id);
    if (input.tagName === 'SELECT') input.setAttribute('aria-label', caption.textContent);
    wrapper.append(caption, input);
    return wrapper;
  }

  function select(name, choices, value) {
    const input = element('select');
    input.name = name;
    for (const [id, label] of Object.entries(choices)) input.append(new Option(t(label), id));
    input.value = value;
    return input;
  }

  function input(name, type, value = '') {
    const result = element('input');
    result.name = name;
    result.type = type;
    result.value = value;
    return result;
  }

  function deleteAction(appId) {
    const control = localAction('Delete application', returnFocus => {
      const item = items.find(candidate => candidate.id === appId);
      if (!item || pendingActions.has(appId)) return;
      return confirmAction('Delete application',
        'Delete “{title}” permanently? Its links will close immediately. Publish will remove its data and builds used only by this application. Backups may still contain copies.',
        async () => {
          const receipt = await api('/apps/' + encodeURIComponent(appId), {
            method: 'DELETE', headers: {'X-Publish-Expected-Version': item.version}, signal,
          });
          if (receipt?.id !== appId || !['deleted', 'deleting'].includes(receipt.status)) {
            throw new TypeError('Invalid application deletion receipt');
          }
          if (!signal.aborted) {
            ++refreshSequence;
            items = items.filter(candidate => candidate.id !== appId);
            rowFeedback.delete(appId);
            if (receipt.status === 'deleting') {
              deletions = [...deletions.filter(deletion => deletion.id !== appId), {id: appId, title: item.name}];
            }
            renderCatalog();
          }
          return receipt;
        }, {
          values: {title: item.name}, signal, returnFocus, reload: refresh,
          success: receipt => receipt.status === 'deleted' ? 'Application deleted.' : null,
          reviewMessage: error => error.code === 'app_deployment_stale'
            ? 'This application changed. Check its current state before trying again.'
            : isUncertainWrite(error) ? 'Could not confirm deletion. Check the current state before trying again.' : undefined,
        });
    });
    control.classList.add('danger');
    control.setAttribute('aria-haspopup', 'dialog');
    return control;
  }

  function accessOperations(controls) {
    const section = element('section');
    section.className = 'material-operations';
    const actions = element('div');
    actions.className = 'material-operation-links';
    actions.append(...controls);
    section.append(element('h3', t('Manage access and deletion')), actions);
    return section;
  }

  function accessEditor(item) {
    const link = item.link;
    const edit = element('form');
    edit.id = 'app-access-form';
    edit.className = 'apps-access';
    edit.dataset.version = link.access_version;
    edit.dataset.appId = item.id;
    edit.innerHTML = sharedAccess('app-edit-', link.access, link.has_password, link.password_hint,
      'Leave blank to keep the existing password.') +
      expiryFields({mode: 'keep', prefix: 'app-edit-', field: makeField, select: makeSelect, escape}) +
      '<p class="callout error" role="alert" hidden></p>';
    const access = edit.elements.access, expiry = edit.elements.expiry;
    const password = edit.elements.password, hint = edit.elements.password_hint;
    const errorTarget = edit.querySelector('[role="alert"]');
    const updateFields = () => {
      const passwordVisible = access.value === 'password';
      edit.querySelector('[data-password]').hidden = !passwordVisible;
      password.disabled = hint.disabled = !passwordVisible;
      password.required = passwordVisible && !link.has_password;
      for (const unit of ['days', 'hours']) {
        const visible = expiry.value === unit;
        edit.querySelector(`[data-expiry-${unit}]`).hidden = !visible;
        edit.elements[`expiry_${unit}`].disabled = !visible;
        edit.elements[`expiry_${unit}`].required = visible;
      }
    };
    const discard = localAction('Discard changes', () => {
      const current = items.find(candidate => candidate.id === item.id);
      if (!current) return;
      edit.remove();
      renderDetails(current);
      detailTabs.select('app-tab-access', {focus: true});
    });
    const lifecycleActions = [];
    const markDirty = () => {
      edit.dataset.dirty = 'true';
      discard.hidden = false;
      for (const operation of lifecycleActions) operation.disabled = true;
    };
    edit.addEventListener('input', markDirty);
    edit.addEventListener('change', () => { updateFields(); markDirty(); });
    edit.addEventListener('submit', async event => {
      event.preventDefault();
      saveFeedback.textContent = '';
      if (detailSave.disabled || edit.inert) return;
      edit.inert = true;
      try {
        await run(detailSave, 'Saving access…', () => {
          if (link.access === 'private' && access.value !== 'private' && expiry.value === 'keep') {
            throw new FeedbackError(t('Choose an explicit expiry when sharing a private material.'));
          }
          const settings = {expected_version: link.access_version, access: access.value};
          const mode = expiry.value;
          if (mode === 'never') settings.expires_at = null;
          if (mode === 'hours' || mode === 'days') settings.expires_at = expiryTimestamp(edit.elements[`expiry_${mode}`].value, mode);
          if (access.value === 'password') {
            if (password.value) settings.password = password.value;
            settings.password_hint = hint.value;
          }
          return api('/apps/' + item.id + '/link', {method: 'PATCH', body: settings});
        }, {...detailOptions, errorTarget, onSuccess: saved => {
          delete edit.dataset.dirty;
          const sameEditor = details.open && edit.isConnected;
          const current = items.find(candidate => candidate.id === item.id);
          if (current && current.link.access_version <= saved.access_version) {
            current.link = {...saved, name: current.link.name, address_version: current.link.address_version};
            renderList();
            if (details.open && selectedApp === item.id) {
              edit.remove();
              renderDetails(current);
            }
          }
          if (sameEditor) saveFeedback.textContent = t('Saved.');
          else notify('Saved.');
        }});
      } finally {
        edit.inert = false;
      }
    });
    lifecycleActions.push(action(link.paused ? 'Resume access' : 'Pause access',
      () => api('/apps/' + item.id + '/link', {method: 'PATCH', body: {expected_version: link.access_version, paused: !link.paused}}), detailOptions),
      action('Expire now',
        () => api('/apps/' + item.id + '/link', {method: 'PATCH', body: {expected_version: link.access_version, expires_at: Math.floor(Date.now() / 1000)}}), detailOptions),
      deleteAction(item.id));
    discard.hidden = true;
    edit.append(accessOperations([...lifecycleActions, discard]));
    updateFields();
    return edit;
  }

  function syncDetailSave() {
    const pane = !panes.overview.hidden ? panes.overview : !panes.access.hidden ? panes.access : null;
    const editor = pane?.querySelector('form');
    detailSave.hidden = !editor;
    if (editor) detailSave.setAttribute('form', editor.id);
    detailSave.disabled = editor?.dataset.conflict === 'true' || editor?.dataset.busy === 'true';
  }

  function deviceName(id) {
    const device = devices.find(candidate => candidate.id === id);
    return device ? `${device.name} (${id})` : id;
  }

  function startBody(item, revision) {
    return {revision_id: revision.id, digest: revision.digest, expected_version: item.version};
  }

  async function refresh({beforeRender} = {}) {
    const sequence = ++refreshSequence;
    const current = () => !signal.aborted && sequence === refreshSequence;
    try {
      const catalog = await api('/apps', {signal});
      if (!current()) return false;
      loadProfile(catalog.resources);
      uploadLimit = catalog.upload_limit;
      const prior = new Map(items.map(item => [item.id, item]));
      items = catalog.items.map(item => {
        const latest = prior.get(item.id);
        if ((latest?.metadata_version ?? 0) <= (item.metadata_version ?? 0)) return item;
        const {name, title, description, metadata_version} = latest;
        return {...item, name, title, description, metadata_version};
      });
      devices = catalog.cli_devices || [];
      drafts = catalog.drafts;
      deletions = catalog.deletions || [];
      beforeRender?.();
      renderCatalog();
      onUsageSnapshot(catalog.usage);
      catalogError.hidden = true;
      stageNew.disabled = false;
      return true;
    } catch (error) {
      if (!current()) return false;
      catalogError.hidden = false;
      onUsageSnapshot(null);
      onError(error);
      return false;
    } finally {
      if (current()) list.setAttribute('aria-busy', 'false');
    }
  }

  function runtime(item) {
    if (item.runtime_unverified) return 'unverified';
    return item.state === 'stopped' && !item.current && item.pending ? 'ready' : item.state;
  }

  function firstStartFailed(item) {
    return runtime(item) === 'ready' && Boolean(item.last_failure);
  }

  function filterState(item) {
    if (firstStartFailed(item)) return 'failed';
    const state = runtime(item);
    return ['starting', 'replacing', 'draining'].includes(state) ? 'busy' : state;
  }

  function runtimeLabel(item) {
    return t(firstStartFailed(item) ? 'Start failed' : runtimeLabels[runtime(item)] || item.state);
  }

  function linkState(link) {
    if (link?.expires_at != null && link.expires_at <= Date.now() / 1000) return 'expired';
    return link?.paused ? 'paused' : 'active';
  }

  function linkStatus(item) {
    const active = item.runtime_unverified ? 'Current status unavailable' :
      item.state === 'running' ? 'Available' : 'Opens when running';
    return {active,
      paused: 'Paused', expired: 'Expired'}[linkState(item.link)];
  }

  function canOpen(item) {
    return item.open_url && item.link && linkStatus(item) === 'Available';
  }

  function appLink(label, url) {
    const anchor = element('a', t(label));
    anchor.href = url;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer';
    return anchor;
  }

  function badge(link) {
    const access = Object.hasOwn(accessLabels, link?.access) ? link.access : 'private';
    const result = element('span');
    result.className = 'access-badge access-' + access;
    result.innerHTML = icon({private: 'owner', password: 'lock', link: 'link'}[access]);
    result.append(element('span', t(accessLabels[access])));
    return result;
  }

  function iconControl(control, glyph, label, item, slot) {
    control.classList.add('icon-button', slot);
    control.innerHTML = icon(glyph);
    control.setAttribute('aria-label', `${t(label)}: ${item.name}`);
    control.dataset.tooltip = t(label);
    return control;
  }

  function runtimeAction(item, options) {
    let control;
    if (item.state === 'running' || item.state === 'draining') {
      const label = item.state === 'running' ? 'Stop' : 'Retry stop';
      control = action(label, () => api('/apps/' + item.id + '/stop', {method: 'POST'}), {...options, operation: 'stop'});
    } else if (item.state === 'stopped' && item.current) {
      control = action('Start', () => api('/apps/' + item.id + '/start', {method: 'POST', body: startBody(item, item.current)}), {...options, operation: 'start', revision: item.current.id});
    }
    if (!control) return null;
    control.dataset.appAction = 'runtime';
    return control;
  }

  function copyLink(item) {
    return localAction('Copy link', button => {
      const parent = button.closest('dialog');
      const isCurrent = () => !signal.aborted && button.isConnected && (!parent || parent.open);
      const output = parent ? detailsErrors : errors;
      output.hidden = true;
      return copyResolvedLink({
        load: async () => {
          const address = await api(applicationAddressEndpoint(item.id));
          return addressURL(address.stable_url);
        },
        isCurrent,
        onCopied: () => notify('Link copied.', parent),
        fallback: url => showManualCopy(url, t('Copy this link')),
      }).catch(error => {
        if (!isCurrent()) return;
        showApplicationError(output, error, {name: output === errors ? item.name : undefined});
      });
    });
  }

  function renderCard(item) {
    const card = element('article');
    card.className = 'material apps-card';
    card.dataset.appRow = item.id;
    const cover = localAction('Details', button => openDetails(item.id, button));
    cover.className = 'material-cover';
    cover.innerHTML = icon('applications');
    cover.setAttribute('aria-label', t('Open details: {title}', {title: item.name}));
    cover.dataset.appAction = 'cover';
    cover.setAttribute('aria-haspopup', 'dialog');
    const info = element('div');
    info.className = 'material-content';
    const title = localAction('Details', button => openDetails(item.id, button));
    title.className = 'material-title';
    title.replaceChildren(element('span', item.name));
    title.dataset.appAction = 'title';
    title.setAttribute('aria-haspopup', 'dialog');
    const fileRow = element('div');
    fileRow.className = 'material-file-row';
    if (item.openings) {
      fileRow.insertAdjacentHTML('beforeend', openingBadge(item.openings, {t, escape, icon}));
      fileRow.lastElementChild.classList.add('apps-openings');
    }
    if (item.pending) {
      const candidate = localAction(item.current ? 'Update ready for review' : 'Release ready for review',
        button => openDetails(item.id, button, 'releases'));
      candidate.className = 'material-statistics apps-pending';
      candidate.setAttribute('aria-haspopup', 'dialog');
      fileRow.append(candidate);
    }
    info.append(title, fileRow);

    const meta = element('div');
    meta.className = 'material-meta';
    const access = element('span');
    access.className = 'material-access';
    const state = element('span', runtimeLabel(item));
    state.className = 'material-size apps-state';
    state.dataset.state = firstStartFailed(item) ? 'failed' : runtime(item);
    access.append(badge(item.link));
    const expires = item.link?.expires_at;
    const expiry = element('span', expires != null ? t('Until {date}', {date: formatDate(expires)}) : t('No expiry'));
    expiry.className = 'material-expiry';
    const availability = linkStatus(item);
    if (availability !== runtimeLabels.unverified) {
      const status = element('span', t(availability));
      status.className = 'material-status';
      access.append(status);
    }
    meta.append(access, expiry, state);

    let primary;
    if (canOpen(item)) {
      primary = appLink('Open', item.open_url);
      primary.className = 'button';
      primary.dataset.appAction = 'runtime';
      primary.setAttribute('aria-label', `${t('Open application')}: ${item.name}`);
    } else if (item.state === 'stopped' && item.current) {
      primary = runtimeAction(item, runtimeOptions);
      primary.setAttribute('aria-label', `${t('Start')}: ${item.name}`);
    } else if (runtime(item) === 'ready' && item.pending) {
      primary = localAction('Review', button => openDetails(item.id, button, 'releases'));
      primary.setAttribute('aria-label', `${t('Review')}: ${item.name}`);
      primary.setAttribute('aria-haspopup', 'dialog');
    }
    primary?.classList.add('apps-primary');
    const copy = item.short_url ? iconControl(copyLink(item), 'link', 'Copy link', item, 'apps-copy') : null;
    const more = iconControl(localAction('Details', button => openDetails(item.id, button)), 'more', 'Details', item, 'apps-more');
    more.setAttribute('aria-haspopup', 'dialog');
    const actions = element('div');
    actions.className = 'material-actions apps-actions';
    if (primary) actions.append(primary);
    if (copy) actions.append(copy);
    actions.append(more);
    card.append(cover, info, meta, actions);
    const feedback = rowFeedback.get(item.id);
    if (feedback) addRowFeedback(card, item, feedback);
    return card;
  }

  function renderList() {
    const locale = document.documentElement.lang;
    const search = query.toLocaleLowerCase(locale);
    const visible = items.filter(item => (
      item.name.toLocaleLowerCase(locale).includes(search) ||
      item.short_url?.toLocaleLowerCase(locale).includes(search)
    ) && linkFilter.includes(linkState(item.link)) &&
      (!runtimeFilter.length || runtimeFilter.includes(filterState(item))));
    list.replaceChildren(...visible.map(renderCard));
    const filtered = query || runtimeFilter.length || !linkFilter.includes('active') ||
      !linkFilter.includes('paused') || linkFilter.includes('expired');
    count.textContent = t('{count} of {total}', {count: visible.length, total: items.length});
    if (visible.length) return;
    const empty = element('div');
    empty.className = 'empty apps-empty';
    if (!linkFilter.length) {
      empty.append(element('h2', t('Choose a status')), element('p', t('Select at least one status to show materials.')));
    } else if (filtered) {
      empty.append(element('h2', t('Nothing found')), element('p', t('Try another search or clear the filters.')));
    } else {
      empty.append(element('h2', t('No staged applications.')));
      if (drafts.length) empty.append(localAction('Resume draft', button => openStage(drafts[0].id, button)));
    }
    list.append(empty);
  }

  function renderCatalog({translate = false} = {}) {
    const titles = deletions.map(deletion => deletion.title);
    if (titles.length !== deletionList.children.length ||
        titles.some((title, index) => title !== deletionList.children[index].textContent)) {
      deletionList.replaceChildren(...titles.map(title => element('li', title)));
    }
    deletionStatus.hidden = !deletions.length;
    const prior = chooseApp.value;
    chooseApp.replaceChildren(new Option(t('New application'), ''));
    for (const draft of drafts) chooseApp.append(new Option(t('{name} (resume draft)', {name: draft.name}), draft.id));
    for (const item of items) chooseApp.append(new Option(item.name, item.id));
    chooseApp.value = [...items, ...drafts].some(item => item.id === prior) ? prior : '';
    renderFields();
    renderList();
    if (details.open) {
      const item = items.find(candidate => candidate.id === selectedApp);
      if (item) renderDetails(item, {translate});
      else details.close();
    }
  }

  function openDetails(id, trigger, pane = 'overview') {
    const item = items.find(candidate => candidate.id === id);
    if (!item || details.open) return;
    selectedApp = id;
    detailEpoch++;
    detailTrigger = trigger;
    detailsErrors.hidden = true;
    detailsStatus.textContent = '';
    saveFeedback.textContent = '';
    renderDetails(item);
    const panel = element('section');
    panel.className = 'viewer-section';
    const loading = element('p', t('Loading…'));
    loading.className = 'subtext';
    loading.setAttribute('role', 'status');
    panel.append(loading);
    panes.statistics.replaceChildren(panel);
    statistics = mountStatistics({
      root: panel, id, kind: 'application', api, t, escape, date, errorMessage, onError, lazy: true,
      isCurrent: () => !signal.aborted && details.open && selectedApp === id,
      onUpdate: value => updateOpenings(id, value),
    });
    details.showModal();
    detailTabs.select(`app-tab-${pane}`, {focus: true});
  }

  function updateOpenings(id, value) {
    const item = items.find(candidate => candidate.id === id);
    if (!item) return;
    item.openings = {guests: value.total, owner: value.owner.total, started_at: value.started_at};
    panes.overview.querySelector('[data-opening-count="guest"]').textContent = openingCount(value.total);
    panes.overview.querySelector('[data-opening-count="owner"]').textContent = openingCount(value.owner.total);
    const button = list.querySelector(`[data-app-row="${CSS.escape(id)}"] .apps-openings`);
    if (button) updateOpeningBadge(button, item.openings, t);
  }

  function openAddressEditor(trigger) {
    const id = selectedApp;
    publicationLink.open(id, trigger, snapshot => {
      const item = items.find(candidate => candidate.id === id);
      if (!item || item.short_url === snapshot.stable_url) return;
      item.short_url = snapshot.stable_url;
      if (item.link) item.link.name = snapshot.link_name;
      for (const anchor of details.querySelectorAll('[data-app-address], [data-material-address]')) {
        anchor.href = addressURL(snapshot.stable_url);
        anchor.textContent = anchor.href;
      }
      renderList();
    }, {kind: 'application'});
  }

  function glance(label, value) {
    const item = element('div');
    item.className = 'material-glance-field';
    item.append(element('small', t(label)), element('strong', value));
    return item;
  }

  function addressGlance(url) {
    const address = glance('Short link', '');
    const anchor = appLink('Short link', url);
    anchor.textContent = url;
    anchor.dataset.appAddress = '';
    address.querySelector('strong').append(anchor);
    return address;
  }

  function applicationLinkOverview(item) {
    const container = element('template');
    container.innerHTML = overviewLink({
      access: item.link ? badge(item.link).outerHTML : '—',
      status: item.link ? t(linkStatus(item)) : '—',
      expiry: item.link?.expires_at == null ? t('No expiry') : formatDate(item.link.expires_at),
      address: item.short_url ? addressURL(item.short_url) : '', t, escape,
    });
    const overview = container.content.firstElementChild;
    if (canOpen(item)) {
      const open = appLink('Open application', item.open_url);
      open.className = 'button primary';
      overview.querySelector('[data-overview-open-actions]').append(open);
    }
    if (item.short_url) {
      editLinkButton ??= localAction('Edit link', openAddressEditor);
      editLinkButton.textContent = t('Edit link');
      editLinkButton.setAttribute('aria-haspopup', 'dialog');
      overview.querySelector('[data-overview-link-actions]').append(copyLink(item), editLinkButton);
    }
    return overview;
  }

  function metadataEditor(item) {
    const editor = element('form');
    editor.id = 'app-metadata-form';
    editor.innerHTML = overviewFields({
      prefix: 'app-metadata', title: item.title ?? item.name, description: item.description, limits, t, escape,
    });
    const output = element('p');
    output.className = 'callout';
    output.hidden = true;
    editor.append(output);
    const {title, summary} = editor.elements;
    const endpoint = '/apps/' + encodeURIComponent(item.id) + '/metadata';
    const active = () => details.open && editor.isConnected && selectedApp === item.id;
    let version = item.metadata_version ?? 0;
    let pending;

    function apply(saved) {
      const current = items.find(candidate => candidate.id === item.id);
      if (current && (current.metadata_version ?? 0) <= saved.metadata_version) {
        Object.assign(current, saved, {name: saved.title});
        const option = [...chooseApp.options].find(candidate => candidate.value === item.id);
        if (option) option.textContent = saved.title;
        renderList();
      }
      if (!active()) return;
      const latest = current && current.metadata_version > saved.metadata_version ? current : saved;
      version = latest.metadata_version;
      editor.dataset.version = String(version);
      delete editor.dataset.conflict;
      delete editor.dataset.dirty;
      title.readOnly = summary.readOnly = Boolean(editor.dataset.busy);
      title.value = latest.title;
      summary.value = latest.description;
      detailTitle.textContent = latest.title;
      clearFeedback(output);
      syncDetailSave();
    }

    function showRecovery(message, action, recover) {
      editor.dataset.conflict = 'true';
      title.readOnly = summary.readOnly = true;
      showFeedback(output, t(message), {kind: 'warning'});
      output.append(localAction(action, recover));
      if (active() && !panes.overview.hidden) output.querySelector('button').focus();
      syncDetailSave();
    }

    function conflict() {
      showRecovery('Application details changed. Discard your edits to load the saved details.', 'Discard changes',
        async button => {
          button.disabled = true;
          try { apply(await api(endpoint)); }
          catch (error) { if (error.status === 401) onError(error); }
          finally { button.disabled = false; }
          if (active() && output.hidden) title.focus();
        });
    }

    async function verify(button) {
      if (button) button.disabled = true;
      try {
        const saved = await api(endpoint);
        if (saved.title === pending.title && saved.description === pending.description) {
          apply(saved);
          if (active()) {
            saveFeedback.textContent = t('Saved.');
            if (button && !panes.overview.hidden) title.focus();
          }
        } else if (active() && saved.metadata_version === pending.expected_version) {
          delete editor.dataset.conflict;
          title.readOnly = summary.readOnly = Boolean(editor.dataset.busy);
          showFeedback(output, t('Application details were not saved. You can try again.'), {dismissible: true, returnFocus: title});
          title.focus();
        } else if (active()) conflict();
      } catch (error) {
        if (error.status === 401) onError(error);
        else if (active() && !button) showRecovery(
          'Could not confirm whether the change was saved. Check the current state before trying again.',
          'Check current state', verify,
        );
      } finally {
        if (button) button.disabled = false;
        if (active()) syncDetailSave();
      }
    }

    editor.dataset.version = String(version);
    editor.addEventListener('input', () => {
      editor.dataset.dirty = 'true';
      saveFeedback.textContent = '';
    });
    editor.addEventListener('submit', async event => {
      event.preventDefault();
      if (!active() || panes.overview.hidden || pendingActions.has(item.id) ||
          editor.dataset.conflict || editor.dataset.busy || !editor.reportValidity()) return;
      if (!title.value.trim()) {
        title.value = '';
        editor.reportValidity();
        return;
      }
      pending = {title: title.value.trim(), description: summary.value, expected_version: version};
      editor.dataset.busy = 'true';
      title.readOnly = summary.readOnly = true;
      clearFeedback(output);
      saveFeedback.textContent = '';
      syncDetailSave();
      try {
        apply(await api(endpoint, {method: 'PATCH', body: pending}));
        if (active()) saveFeedback.textContent = t('Saved.');
      } catch (error) {
        if (!active()) return;
        if (error.status === 401) onError(error);
        else if (error.code === 'app_metadata_changed') conflict();
        else if (isUncertainWrite(error)) await verify();
        else showFeedback(output, errorMessage(error), {dismissible: true, returnFocus: title});
      } finally {
        delete editor.dataset.busy;
        title.readOnly = summary.readOnly = Boolean(editor.dataset.conflict);
        if (active()) syncDetailSave();
      }
    });
    return editor;
  }

  function runtimeOverview(item) {
    const overview = element('section');
    overview.className = 'apps-overview-group';
    overview.append(element('h3', t('Runtime')));
    const actions = element('div');
    actions.className = 'apps-detail-actions material-operation-links';
    actions.append(element('strong', runtimeLabel(item)));
    const lifecycle = runtimeAction(item, detailOptions);
    if (lifecycle) actions.append(lifecycle);
    if (item.pending) actions.append(localAction('Review release', () => detailTabs.select('app-tab-releases', {focus: true})));
    overview.append(actions);
    if (item.last_failure) {
      const failure = element('div');
      failure.className = 'callout error';
      failure.append(element('strong', t('Last failed attempt · {date}', {date: formatDate(item.last_failure.time)})),
        element('p', applicationError({code: item.last_failure.code, status: 500})));
      overview.append(failure);
    }
    const resourcesSummary = element('div');
    resourcesSummary.className = 'material-glance';
    resourcesSummary.append(glance('CPU (millicores)', formatNumber(item.resources.cpu_millis)),
      glance('Memory (MiB)', formatNumber(item.resources.memory_mib)),
      glance('Persistent storage (MiB)', formatNumber(item.resources.storage_mib)));
    overview.append(element('h3', t('Resources')), resourcesSummary);
    return overview;
  }

  function renderDetails(item, {translate = false} = {}) {
    detailTitle.textContent = item.name;
    const summary = element('template');
    summary.innerHTML = openingSummary({
      headingId: 'app-opening-heading',
      guests: item.openings?.guests,
      owner: item.openings?.owner,
      history: true, t, escape,
    });
    const overview = applicationLinkOverview(item);
    const runtime = runtimeOverview(item);
    const editor = panes.overview.querySelector('#app-metadata-form');
    if (editor) {
      editor.previousElementSibling.replaceWith(overview);
      editor.nextElementSibling.replaceWith(summary.content.firstElementChild);
      panes.overview.lastElementChild.replaceWith(runtime);
      if (!editor.dataset.dirty && !editor.dataset.busy && (translate || editor.dataset.version !== String(item.metadata_version ?? 0))) {
        editor.replaceWith(metadataEditor(item));
      }
    } else {
      panes.overview.replaceChildren(overview, metadataEditor(item), summary.content.firstElementChild, runtime);
    }

    const access = panes.access.querySelector('.apps-access');
    if (item.link) {
      const summary = element('div');
      summary.className = 'material-glance';
      if (item.short_url) summary.append(addressGlance(item.short_url));
      summary.append(glance('Link status', t(linkStatus(item))));
      const sameApp = access?.dataset.appId === item.id;
      const versionChanged = access?.dataset.version !== String(item.link.access_version);
      if (sameApp && access.dataset.dirty === 'true') {
        panes.access.firstElementChild.replaceWith(summary);
        if (versionChanged) {
          access.dataset.conflict = 'true';
          const warning = access.querySelector('[role="alert"]');
          warning.textContent = t('Access settings changed. Discard your edits to load the saved settings.');
          warning.hidden = false;
        }
      } else if (translate || versionChanged || !sameApp) {
        panes.access.replaceChildren(summary, accessEditor(item));
        mountPasswordEditors({root: details, getSession, getDialogEpoch: () => detailEpoch, t, onError});
      } else {
        panes.access.firstElementChild.replaceWith(summary);
      }
    } else {
      panes.access.replaceChildren(accessOperations([deleteAction(item.id)]));
    }
    syncDetailSave();

    const approved = panes.releases.querySelector('[name="allow_updates"]:checked')?.dataset.candidate;
    panes.releases.replaceChildren();
    if (item.current) panes.releases.append(releaseSection('Last applied release', item.current.digest));
    if (item.pending) {
      const pending = releaseSection('Build pending review', item.pending.digest);
      const allow = input('allow_updates', 'checkbox');
      allow.dataset.candidate = item.pending.id;
      allow.checked = approved === item.pending.id;
      if (item.pending.submitted_by) {
        pending.append(element('p', t('Submitted by {device}', {device: deviceName(item.pending.submitted_by)})));
        const approval = element('label');
        approval.className = 'checkbox-label apps-approval';
        approval.append(allow, element('span', t('Allow this device to apply updates for 7 days. Updates can access this application’s persistent storage.')));
        pending.append(approval);
      }
      if (['running', 'stopped'].includes(item.state)) {
        const apply = action(item.state === 'running' ? 'Apply update' : 'Approve and start', () => {
          const body = startBody(item, item.pending);
          if (allow.checked) body.allow_updates_until = Math.floor(Date.now() / 1000) + 7 * 24 * 3600;
          return api('/apps/' + item.id + '/start', {method: 'POST', body});
        }, {...detailOptions, operation: item.state === 'running' ? 'update' : 'start', revision: item.pending.id});
        apply.className = 'primary';
        pending.append(apply);
      }
      panes.releases.append(pending);
    }
    if (item.delegate) {
      const delegation = releaseSection('Device updates');
      delegation.append(element('p', t('Updates allowed for {device} until {date}.', {
        device: deviceName(item.delegate), date: formatDate(item.delegate_until),
      })), action('Revoke update permission', () => api('/apps/' + item.id + '/delegation/revoke', {method: 'POST'}), detailOptions));
      panes.releases.append(delegation);
    }
    panes.releases.append(localAction('Upload new build', button => openStage(item.id, button)));
  }

  function releaseSection(label, digest) {
    const section = element('section');
    section.className = 'apps-release';
    section.append(element('h3', t(label)));
    if (digest) section.append(element('code', digest));
    return section;
  }

  detailClose.innerHTML = icon('close');
  detailClose.addEventListener('click', () => details.close());
  panes.overview.addEventListener('click', event => {
    if (event.target.closest('[data-open-material-statistics]')) detailTabs.select('app-tab-statistics', {focus: true});
  });
  details.addEventListener('close', () => {
    if (!signal.aborted && !details.open) {
      const replacement = root.querySelector(`[data-app-row="${CSS.escape(selectedApp || '')}"]`);
      const trigger = detailTrigger?.isConnected ? detailTrigger : [...(replacement?.querySelectorAll('[data-app-action]') || [])]
        .find(control => control.dataset.appAction === detailTrigger?.dataset.appAction);
      (trigger || replacement?.querySelector('.material-title') || stageNew).focus({preventScroll: true});
    }
    if (!details.open) {
      publicationLink.close(details);
      detailEpoch++;
      clearPasswordEditors(details);
      void statistics?.then(panel => panel.dispose());
      statistics = selectedApp = detailTrigger = editLinkButton = undefined;
      for (const pane of Object.values(panes)) pane.replaceChildren();
    }
  });

  async function reserveDraft(selection, edits) {
    const name = selection.get('name').trim();
    const profile = Object.fromEntries(resources.map(key => [key, Number(selection.get(key))]));
    if (profile.storage_mib && profile.storage_mib < profiles.minimum_volume_mib) {
      throw new FeedbackError(t('Use 0 or at least {value} MiB.', {value: formatNumber(profiles.minimum_volume_mib)}));
    }
    if (!draftAttempt || draftAttempt.name !== name || resources.some(key => draftAttempt.profile[key] !== profile[key])) {
      draftAttempt = {name, profile, requestId: requestId()};
    }
    const attempt = draftAttempt;
    attempt.draft ??= await api('/apps/drafts', {method: 'POST', body: {name, ...profile, request_id: attempt.requestId}});
    if (attempt.appliedLinkEdits === edits) return attempt.draft;
    const path = '/apps/' + attempt.draft.id + '/link';
    const access = selection.get('access');
    const settings = {access};
    if (selection.get('link')) settings.name = selection.get('link');
    if (access !== 'private') {
      const expiry = selection.get('expiry');
      settings.expires_at = expiry === 'never' ? null : expiryTimestamp(selection.get(`expiry_${expiry}`), expiry);
    }
    if (access === 'password') {
      settings.password = selection.get('password');
      settings.password_hint = selection.get('password_hint');
    }
    if (attempt.link) settings.expected_version = attempt.link.access_version;
    try {
      attempt.link = await api(path, {method: 'PATCH', body: settings});
    } catch (error) {
      if (error.code !== 'app_access_changed') throw error;
      const current = await api(path, {method: 'PATCH', body: {}});
      attempt.link = await api(path, {method: 'PATCH', body: {...settings, expected_version: current.access_version}});
    }
    attempt.appliedLinkEdits = edits;
    return attempt.draft;
  }

  form.addEventListener('change', renderFields);
  form.addEventListener('input', event => {
    if (linkFields.includes(event.target.name)) linkEdits++;
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    run(event.submitter, 'Verifying and sending the build…', async () => {
      const selection = new FormData(form);
      const edits = linkEdits;
      const file = selection.get('image');
      if (!file.size || file.size > uploadLimit) {
        throw new FeedbackError(t('Choose a build archive up to {value} MiB.', {value: formatNumber(Math.floor(uploadLimit / 1024 ** 2))}));
      }
      const chosen = lockedApp || selection.get('app');
      const known = items.find(item => item.id === chosen);
      const bytes = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
      const digest = 'sha256:' + Array.from(new Uint8Array(bytes), hex => hex.toString(16).padStart(2, '0')).join('');
      const staged = known || drafts.find(item => item.id === chosen) || await reserveDraft(selection, edits);
      const uploadIdentity = `${staged.id}/${digest}`;
      if (imageAttempt?.identity !== uploadIdentity) {
        imageAttempt = {identity: uploadIdentity, requestId: requestId(), expectedVersion: known?.version};
      }
      const headers = {'Content-Type': 'application/octet-stream', 'X-Publish-Request-Id': imageAttempt.requestId};
      if (imageAttempt.expectedVersion) headers['X-Publish-Expected-Version'] = imageAttempt.expectedVersion;
      try {
        await api('/apps/' + staged.id + '/images/' + digest, {method: 'PUT', body: file, headers});
      } catch (error) {
        if (error.code === 'app_deployment_stale') imageAttempt = undefined;
        throw error;
      }
      if (draftAttempt?.draft?.id === staged.id) draftAttempt = undefined;
      imageAttempt = undefined;
      form.reset();
      stageDialog.close();
    }, {errorTarget: stageErrors, statusTarget: stageStatus, refreshOnError: true, operation: 'upload'});
  });

  const formatNumber = value => new Intl.NumberFormat(document.documentElement.lang).format(value);
  const formatDate = timestamp => date(timestamp * 1000);

  stageNew.disabled = true;
  stageNew.addEventListener('click', () => openStage(), {signal});
  catalogError.querySelector('button').addEventListener('click', () => void refresh(), {signal});
  deletionStatus.querySelector('button').addEventListener('click', async event => {
    const check = event.currentTarget;
    check.disabled = true;
    const updated = await refresh();
    if (signal.aborted) return;
    check.disabled = false;
    if (updated && deletionStatus.hidden) notify('Application cleanup complete.');
    (deletionStatus.hidden ? stageNew : check).focus({preventScroll: true});
  }, {signal});
  stageDialog.addEventListener('cancel', event => {
    if (formSubmit.getAttribute('aria-disabled') === 'true') event.preventDefault();
  });
  stageDialog.querySelector('[method="dialog"]').addEventListener('submit', event => {
    if (formSubmit.getAttribute('aria-disabled') === 'true') event.preventDefault();
  });
  stageDialog.addEventListener('close', () => {
    clearPasswordEditors(stageDialog, t);
    stageEpoch++;
    lockedApp = undefined;
    chooseApp.disabled = false;
    if (!signal.aborted) {
      const fallback = details.open ? details.querySelector('[aria-selected="true"]') : stageNew;
      (stageTrigger?.isConnected ? stageTrigger : fallback).focus({preventScroll: true});
    }
    stageTrigger = undefined;
  });
  translateStatic(root);
  detailClose.dataset.tooltip = t('Close');
  status.textContent = t('Loading…');
  void refresh().finally(() => { status.textContent = ''; });

  return {
    refresh,
    dispose() {
      lifetime.abort();
      publicationLink.close(details);
      void statistics?.then(panel => panel.dispose());
      if (stageDialog.open) stageDialog.close();
      if (details.open) details.close();
    },
    setLayout(layout) {
      list.classList.toggle('list', layout !== 'grid');
      list.classList.toggle('grid', layout === 'grid');
    },
    setQuery(value) {
      query = value.trim();
      if (profiles) renderList();
    },
    setFilters({linkStates, runtimeStates}) {
      linkFilter = linkStates;
      runtimeFilter = runtimeStates;
      if (profiles) renderList();
    },
    translate() {
      translateStatic(root);
      detailClose.dataset.tooltip = t('Close');
      if (profiles) renderCatalog({translate: true});
      void statistics?.then(panel => panel.render());
    },
  };
}
