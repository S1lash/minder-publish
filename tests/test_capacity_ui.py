"""Exercise the shared Usage disclosure and independent owner snapshot lifecycles."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "src/minder_publish/server/web"


@pytest.mark.skipif(not shutil.which("node"), reason="Node is required for UI checks")
def test_usage_names_each_limit_and_keeps_snapshots_scoped_to_owner():
    source = (WEB / "applications-capacity.js").read_text().replace("export function", "function")
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');

class Element {
  handlers = {};
  attributes = {};
  children = new Map();
  setAttribute(key, value) { this.attributes[key] = value; }
  getAttribute(key) { return this.attributes[key]; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  focus() { this.focused = true; }
  contains(element) {
    return element === this || [...this.children.values()].some(child => child.contains(element));
  }
  querySelector(selector) {
    if (!this.children.has(selector)) this.children.set(selector, new Element());
    return this.children.get(selector);
  }
}

async function verify() {
  const root = new Element();
  const document = new Element();
  document.documentElement = {lang: 'en'};
  let now = 100000;
  const context = {document, Date: {now: () => now}};
  vm.createContext(context);
  vm.runInContext(SOURCE, context);

  const settings = (used, count) => ({
    limits: {publication_count: 10},
    storage: {used_bytes: used, quota_bytes: 100, publication_count: count, reserved_bytes: 2}
  });
  const quota = (used, limit) => ({used, limit});
  const apps = runner => ({
    runner_available: runner,
    capacity: {
      applications: quota(7, 20), slots: runner ? quota(1, 4) : quota(null, null),
      cpu_millis: runner ? quota(750, 1000) : quota(null, null),
      memory_mib: runner ? quota(64, 512) : quota(null, null),
      storage_mib: runner ? quota(100, 800) : quota(null, null),
    },
  });
  const flush = () => new Promise(setImmediate);
  let session = {authenticated: false, application_hosting: true};
  let materialSnapshot = null;
  const materialRequests = [];
  const appRequests = [];
  const capacity = context.mountCapacity({
    root,
    t: (key, values = {}) => key.replace(/\{(\w+)\}/g, (match, name) => values[name] ?? match),
    bytes: value => `${value} B`,
    getSession: () => session,
    refreshSettings: current => new Promise((resolve, reject) => {
      materialRequests.push({
        resolve: next => {
          if (current()) materialSnapshot = next;
          resolve(materialSnapshot);
        },
        reject,
      });
    }),
    fetchAppCapacity: () => new Promise((resolve, reject) => appRequests.push({resolve, reject})),
  });

  const materials = root.querySelector('[data-capacity-group="materials"]');
  const applications = root.querySelector('[data-capacity-group="applications"]');
  const field = (group, key) => group.querySelector(`[data-capacity="${key}"]`);
  const peak = group => group.querySelector('.capacity-peak');
  const text = (group, key) => field(group, key).textContent;
  const refresh = field(root, 'refresh');
  const openDetails = () => {
    root.open = true;
    root.handlers.toggle();
  };

  capacity.render(session, null);
  assert.equal(root.hidden, true);
  assert.equal(appRequests.length, 0, 'app capacity is private');
  session = {authenticated: true};
  materialSnapshot = settings(60, 3);
  capacity.render(session, materialSnapshot);
  assert.equal(root.hidden, false);
  assert.equal(applications.hidden, true);
  assert.equal(appRequests.length, 0, 'app capacity is opt-in');
  assert.equal(text(materials, 'fullest'), 'Storage in use · 60% of limit');
  assert.equal(peak(materials).querySelector('.capacity-fill').getAttribute('stroke-dasharray'), '60 100');
  assert.equal(text(materials, 'storage'), '60 B / 100 B');
  assert.equal(text(materials, 'records'), '3 / 10');
  assert.equal(text(materials, 'reserved'), '2 B');
  assert.match(text(materials, 'status'), /^Updated /);
  openDetails();
  assert.equal(materialRequests.length, 0, 'opening a fresh snapshot should not rescan storage');
  let prevented = false;
  root.handlers.keydown({key: 'Escape', preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal(root.open, false);
  assert.equal(root.querySelector('summary').focused, true);

  session = {authenticated: true, application_hosting: true};
  capacity.render(session, materialSnapshot);
  assert.equal(applications.hidden, false);
  assert.equal(appRequests.length, 1);
  appRequests[0].resolve(apps(true));
  await flush();
  assert.equal(text(applications, 'fullest'), 'CPU reserved · 75% of limit');
  assert.equal(text(applications, 'cpu_millis'), '750 / 1,000 millicores');

  now += 30001;
  openDetails();
  assert.equal(refresh.getAttribute('aria-disabled'), 'true');
  refresh.handlers.click();
  assert.equal(materialRequests.length, 1);
  assert.equal(appRequests.length, 2);
  materialRequests[0].resolve(settings(35, 8));
  appRequests[1].resolve(apps(false));
  await flush();
  assert.equal(refresh.getAttribute('aria-disabled'), undefined);
  assert.equal(text(materials, 'fullest'), 'Catalog records · 80% of limit');
  assert.equal(peak(applications).hidden, true);
  assert.equal(text(applications, 'applications'), '7 / 20');
  assert.equal(text(applications, 'slots'), '—');
  assert.match(text(applications, 'status'), /Runner capacity is unavailable/);

  refresh.handlers.click();
  assert.equal(materialRequests.length, 2);
  assert.equal(appRequests.length, 3);
  materialRequests[1].reject(new Error('settings request unavailable'));
  appRequests[2].resolve(apps(true));
  await flush();
  assert.equal(peak(materials).hidden, true);
  assert.equal(text(materials, 'records'), '8 / 10');
  assert.match(text(materials, 'status'), /may be out of date/);
  assert.equal(text(applications, 'fullest'), 'CPU reserved · 75% of limit');

  document.handlers.focusin({target: refresh});
  assert.equal(root.open, true);
  document.handlers.focusin({target: {contains: element => element === root}});
  assert.equal(root.open, true, 'containing landmark focus preserves the disclosure');
  document.handlers.focusin({target: new Element()});
  assert.equal(root.open, false);
  capacity.invalidate();
  assert.equal(materialRequests.length, 2, 'closed disclosure defers material invalidation');
  openDetails();
  assert.equal(materialRequests.length, 3);
  refresh.handlers.click();
  refresh.handlers.click();
  assert.equal(appRequests.length, 4, 'in-flight standalone app refreshes are deduplicated');
  capacity.setApplicationSnapshot(apps(true));
  appRequests[3].resolve(apps(false));
  await flush();
  assert.equal(text(applications, 'cpu_millis'), '750 / 1,000 millicores',
    'a late standalone response cannot replace an accepted catalog snapshot');
  capacity.setApplicationSnapshot(null);
  assert.match(text(applications, 'status'), /may be out of date/);
  assert.equal(text(applications, 'cpu_millis'), '750 / 1,000 millicores');
  refresh.handlers.click();
  assert.equal(appRequests.length, 5);

  session = {authenticated: false};
  materialSnapshot = null;
  capacity.render(session, materialSnapshot);
  materialRequests[2].resolve(settings(99, 9));
  appRequests[4].resolve(apps(true));
  await flush();
  assert.equal(materialSnapshot, null, 'old request cannot restore signed-out owner data');
  assert.equal(text(applications, 'applications'), '—');
  assert.equal(root.hidden, true);
  assert.equal(root.open, false);
}

verify().catch(error => { console.error(error); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(source), 1)
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="Node is required for UI checks")
def test_capacity_uses_highest_ratio_and_keeps_refresh_scoped_to_owner():
    source = (WEB / "capacity.js").read_text().replace("export function", "function")
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');

class Element {
  handlers = {};
  attributes = {};
  setAttribute(key, value) { this.attributes[key] = value; }
  getAttribute(key) { return this.attributes[key]; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  focus() { this.focused = true; }
  contains(element) { return element === this; }
}

async function verify() {
  const root = new Element();
  const children = new Map();
  root.querySelector = selector => {
    if (!children.has(selector)) children.set(selector, new Element());
    return children.get(selector);
  };
  const field = key => root.querySelector(`[data-capacity="${key}"]`);
  root.contains = element => element === root || [...children.values()].includes(element);
  const document = new Element();
  document.documentElement = {lang: 'en'};
  let now = 100000;
  const context = {document, Date: {now: () => now}};
  vm.createContext(context);
  vm.runInContext(SOURCE, context);

  const settings = (used, count) => ({
    limits: {publication_count: 10},
    storage: {used_bytes: used, quota_bytes: 100, publication_count: count, reserved_bytes: 2}
  });
  let snapshot = settings(60, 3);
  let release;
  let requests = 0;
  const capacity = context.mountCapacity({
    root,
    t: (key, values = {}) => key.replace('{time}', values.time ?? ''),
    bytes: value => `${value} B`,
    getSettings: () => snapshot,
    refreshSettings: isCurrent => new Promise(resolve => {
      requests++;
      release = next => {
        if (isCurrent()) snapshot = next;
        resolve();
      };
    })
  });

  capacity.render(snapshot);
  assert.equal(root.hidden, false);
  assert.equal(root.querySelector('summary').getAttribute('aria-label'), '60% Usage');
  assert.equal(root.querySelector('.capacity-fill').getAttribute('stroke-dasharray'), '60 100');
  assert.equal(field('storage').textContent, '60 B / 100 B');
  assert.equal(field('records').textContent, '3 / 10');
  assert.equal(field('reserved').textContent, '2 B');
  assert.match(field('updated').textContent, /^Updated /);

  function openDetails() {
    root.open = true;
    root.handlers.toggle();
  }
  openDetails();
  assert.equal(requests, 0, 'opening a fresh snapshot should not rescan storage');
  let prevented = false;
  root.handlers.keydown({key: 'Escape', preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal(root.open, false);
  assert.equal(root.querySelector('summary').focused, true);
  now += 30001;
  openDetails();
  assert.equal(field('refresh').getAttribute('aria-disabled'), 'true');
  await field('refresh').handlers.click();
  assert.equal(requests, 1, 'opening and clicking while pending should share one request');
  release(settings(35, 8));
  await new Promise(setImmediate);
  assert.equal(root.querySelector('.capacity-percent').textContent, '80%');
  assert.equal(field('records').textContent, '8 / 10');
  assert.equal(field('refresh').getAttribute('aria-disabled'), undefined);

  document.handlers.focusin({target: field('refresh')});
  assert.equal(root.open, true);
  document.handlers.focusin({target: {contains: element=>element===root}});
  assert.equal(root.open, true, 'containing landmark focus must preserve the disclosure');
  document.handlers.focusin({target: new Element()});
  assert.equal(root.open, false);
  capacity.invalidate();
  openDetails();
  assert.equal(requests, 2, 'publication invalidation should refresh without waiting 30 seconds');
  snapshot = null;
  capacity.render(null);
  release(settings(99, 9));
  await new Promise(setImmediate);
  assert.equal(snapshot, null, 'old request cannot restore signed-out owner data');
  assert.equal(root.hidden, true);
  assert.equal(root.open, false);
}

verify().catch(error => { console.error(error); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(source), 1)
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
