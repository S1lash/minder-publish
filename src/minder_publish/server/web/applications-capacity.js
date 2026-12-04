const SNAPSHOT_MAX_AGE_MS = 30_000;

const MATERIAL_METRICS = [
  ['storage', 'Storage in use'],
  ['records', 'Catalog records'],
];
const APP_METRICS = [
  ['applications', 'Applications'],
  ['slots', 'Running slots'],
  ['cpu_millis', 'CPU reserved', '{value} millicores'],
  ['memory_mib', 'Memory reserved', '{value} MiB'],
  ['storage_mib', 'Persistent storage', '{value} MiB'],
];

function materialMetrics(settings) {
  const storage = settings?.storage;
  return {
    storage: {used: storage?.used_bytes, limit: storage?.quota_bytes},
    records: {used: storage?.publication_count, limit: settings?.limits?.publication_count},
  };
}

function validMetric(metric) {
  return Number.isFinite(metric?.used) && metric.used >= 0 &&
    Number.isFinite(metric?.limit) && metric.limit >= 0;
}

export function mountCapacity({root, t, bytes, getSession, refreshSettings, fetchAppCapacity, hasApplicationView = () => false, onApplicationStatusChange}) {
  const summary = root.querySelector('summary');
  const refresh = root.querySelector('[data-capacity="refresh"]');
  const groups = Object.fromEntries(['materials', 'applications'].map(name => [name, {
    name, element: root.querySelector(`[data-capacity-group="${name}"]`),
    snapshot: null, updatedAt: 0, revision: 0,
    pending: null, error: false, dirty: false,
  }]));
  let owner;
  const available = group => owner?.authenticated === true && getSession() === owner &&
    (group.name === 'materials' || owner.application_hosting === true);
  const field = (group, key) => group.element.querySelector(`[data-capacity="${key}"]`);

  function updateSnapshot(group, snapshot) {
    group.snapshot = snapshot;
    group.updatedAt = snapshot ? Date.now() : 0;
    group.error = false;
    group.dirty = false;
    group.revision++;
  }

  function renderGroup(group) {
    const apps = group.name === 'applications';
    group.element.hidden = !available(group);
    const entries = apps ? APP_METRICS : MATERIAL_METRICS;
    const metrics = apps ? group.snapshot?.capacity : materialMetrics(group.snapshot);
    const language = document.documentElement.lang;
    const number = new Intl.NumberFormat(language);
    const percent = new Intl.NumberFormat(language, {style: 'percent', maximumFractionDigits: 1});
    let complete = !!group.snapshot && !group.error && !group.dirty &&
      (!apps || group.snapshot.runner_available === true);
    let fullest;
    for (const [key, label, unit] of entries) {
      const metric = metrics?.[key];
      let value = '—';
      if (validMetric(metric)) {
        const format = key === 'storage' ? bytes : amount => number.format(amount);
        value = `${format(metric.used)} / ${format(metric.limit)}`;
        if (unit) value = t(unit, {value});
        if (metric.limit > 0) {
          const ratio = metric.used / metric.limit;
          if (!fullest || ratio > fullest.ratio) fullest = {label, ratio};
        } else if (metric.used > 0) complete = false;
      } else complete = false;
      field(group, key).textContent = value;
    }
    if (!apps) {
      const reserved = group.snapshot?.storage?.reserved_bytes;
      field(group, 'reserved').textContent = Number.isFinite(reserved) ? bytes(reserved) : '—';
    }
    const peak = group.element.querySelector('.capacity-peak');
    const showPeak = complete && !!fullest;
    peak.hidden = !showPeak;
    field(group, 'fullest').textContent = showPeak
      ? t('{quota} · {percent} of limit', {quota: t(fullest.label), percent: percent.format(fullest.ratio)}) : '';
    peak.querySelector('.capacity-fill').setAttribute('stroke-dasharray',
      `${showPeak ? Math.min(100, fullest.ratio * 100) : 0} 100`);
    let status;
    if (group.error) {
      status = t(group.snapshot ? 'Could not refresh capacity. The displayed values may be out of date.' :
        'Could not refresh capacity.');
    } else if (group.pending || group.dirty || !group.snapshot) status = t('Loading…');
    else if (apps && group.snapshot.runner_available === false) status = t('Runner capacity is unavailable.');
    else {
      const time = new Intl.DateTimeFormat(language, {timeStyle: 'short'}).format(group.updatedAt);
      status = t('Updated {time}', {time});
    }
    field(group, 'status').textContent = status;
    if (apps) onApplicationStatusChange?.();
  }

  function applicationStatus() {
    const group = groups.applications;
    if (group.error) return 'Could not refresh capacity.';
    if (group.pending || group.dirty || !group.snapshot) return 'Loading…';
    return group.snapshot.runner_available ? 'Available' : 'Runner capacity is unavailable.';
  }

  function renderRefreshState() {
    const active = Object.values(groups).filter(available);
    if (active.length && active.every(group => group.pending)) refresh.setAttribute('aria-disabled', 'true');
    else refresh.removeAttribute('aria-disabled');
  }

  async function reload(group) {
    if (!available(group) || group.pending) return;
    const revision = group.revision;
    const request = {};
    const current = () => available(group) && group.revision === revision;
    group.pending = request;
    renderGroup(group);
    renderRefreshState();
    try {
      const snapshot = group.name === 'materials' ? await refreshSettings(current) : await fetchAppCapacity();
      if (current() && snapshot !== undefined) updateSnapshot(group, snapshot);
    } catch {
      if (current()) {
        group.error = true;
        group.dirty = false;
      }
    } finally {
      if (group.pending === request) {
        group.pending = null;
        renderGroup(group);
        renderRefreshState();
        if (group.dirty) void reload(group);
      }
    }
  }

  function refreshStale() {
    for (const group of Object.values(groups)) {
      if ((group.name === 'applications' && hasApplicationView()) || group.error || group.dirty ||
          !group.snapshot || Date.now() - group.updatedAt >= SNAPSHOT_MAX_AGE_MS) {
        void reload(group);
      }
    }
  }

  refresh.addEventListener('click', () => {
    if (refresh.getAttribute('aria-disabled') === 'true') return;
    for (const group of Object.values(groups)) void reload(group);
  });
  root.addEventListener('toggle', () => {
    if (root.open) refreshStale();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    if (root.open) refreshStale();
    else if (hasApplicationView()) void reload(groups.applications);
  });

  function dismissOutside(event) {
    if (root.open && !root.contains(event.target)) root.open = false;
  }
  document.addEventListener('pointerdown', dismissOutside);
  document.addEventListener('focusin', event => {
    if (!event.target.contains(root)) dismissOutside(event);
  });
  root.addEventListener('keydown', event => {
    if (event.key === 'Escape' && root.open) {
      event.preventDefault();
      root.open = false;
      summary.focus();
    }
  });
  return {
    applicationStatus,
    setApplicationSnapshot(snapshot) {
      const group = groups.applications;
      if (!available(group)) return;
      group.pending = null;
      if (snapshot) updateSnapshot(group, snapshot);
      else {
        group.revision++;
        group.error = true;
        group.dirty = false;
      }
      renderGroup(group);
      renderRefreshState();
    },
    open() {
      root.open = true;
      summary.focus();
    },
    render(session, settings) {
      const ownerChanged = session !== owner;
      owner = session;
      if (ownerChanged) {
        for (const group of Object.values(groups)) {
          updateSnapshot(group, null);
          group.pending = null;
        }
      }
      root.hidden = !owner?.authenticated;
      if (root.hidden || ownerChanged) root.open = false;
      if (settings !== groups.materials.snapshot) updateSnapshot(groups.materials, settings);
      for (const group of Object.values(groups)) renderGroup(group);
      renderRefreshState();
      if (ownerChanged) void reload(groups.applications);
    },
    invalidate() {
      const group = groups.materials;
      if (!available(group)) return;
      group.dirty = true;
      group.error = false;
      group.revision++;
      renderGroup(group);
      if (root.open) void reload(group);
    },
  };
}
