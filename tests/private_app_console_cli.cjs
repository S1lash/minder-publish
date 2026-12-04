// Synthetic browser contract for owner-controlled CLI intake and releases.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PUBLISH_APP_BROWSER_PLAYWRIGHT);
const web = path.resolve(__dirname, '../src/minder_publish/server/web');
const now = Math.floor(Date.now() / 1000);
const device = {id: 'device-1', name: 'Build laptop', intake_until: null};
const app = {
  id: 'app-1', name: 'Fixture', state: 'stopped', version: 4,
  resources: {cpu_millis: 200, memory_mib: 128, storage_mib: 64},
  link: {access: 'private'}, current: {id: 'old', digest: 'sha256:old'},
  pending: {id: 'new', digest: 'sha256:new', submitted_by: device.id},
  delegate: device.id, delegate_until: now + 3600,
  last_failure: {code: 'start_failed', time: now},
};
const requests = [];
let failCatalog = false;
(async () => {
  const browser = await chromium.launch({executablePath: process.env.PUBLISH_APP_BROWSER_CHROMIUM, headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 320, height: 700}, colorScheme: 'dark'});
    page.setDefaultTimeout(5000);
    await page.route('https://fixture.test/**', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.pathname === '/apps') {
        const markup = fs.readFileSync(path.join(web, 'index.html'), 'utf8')
          .replace(/<!-- owner-usage-start -->[\s\S]*?<!-- owner-usage-end -->/, fs.readFileSync(path.join(web, 'applications-capacity.html'), 'utf8').trim())
          .replace('/static/capacity.css', '/static/applications-capacity.css')
          .replace('<!-- owner-application-view -->', fs.readFileSync(path.join(web, 'applications.html'), 'utf8'))
          .replace('</head>', '<link rel="stylesheet" href="/static/applications.css"></head>');
        return route.fulfill({contentType: 'text/html', body: markup});
      }
      if (url.pathname.startsWith('/static/')) {
        const file = path.join(web, path.basename(url.pathname));
        return route.fulfill({contentType: file.endsWith('.js') ? 'application/javascript' : file.endsWith('.json') ? 'application/json' : 'text/css', body: fs.existsSync(file) ? fs.readFileSync(file) : ''});
      }
      const body = request.postData() ? JSON.parse(request.postData()) : null;
      requests.push({method: request.method(), path: url.pathname, body});
      let data = {};
      if (url.pathname === '/api/v1/session') data = {authenticated: true, application_hosting: true, csrf_token: 'fixture'};
      if (url.pathname === '/api/v1/settings') data = {defaults: {timezone: 'browser'}, limits: {password_hint_characters: 120}};
      if (url.pathname === '/api/v1/distribution') data = {instance_url: 'https://fixture.test', mcp_url: 'https://fixture.test/mcp'};
      if (url.pathname === '/api/v1/connections') data = {enabled: false, connections: []};
      if (url.pathname === '/api/v1/capabilities') data = {limits: {}};
      if (url.pathname === '/api/v1/tokens') data = [
        {id: device.id, name: device.name, scope: 'materials:manage'},
        {id: 'reader', name: 'Read only', scope: 'materials:read'},
        {id: 'revoked', name: 'Old laptop', scope: 'materials:manage', revoked_at: '2026-11-01T00:00:00Z'},
      ];
      if (url.pathname === '/api/v1/apps' && failCatalog) {
        failCatalog = false;
        return route.fulfill({status: 503, json: {error: {message: 'Unavailable'}}});
      }
      const usage = {runner_available:true,capacity:{applications:{used:1,limit:10},
        slots:{used:Number(app.state==='running'),limit:2},cpu_millis:{used:0,limit:1000},
        memory_mib:{used:0,limit:2048},storage_mib:{used:64,limit:1536}}};
      if (url.pathname === '/api/v1/apps/capacity') data = usage;
      if (url.pathname === '/api/v1/apps') data = {items: [app], drafts: [], cli_devices: [device], upload_limit: 1000, usage,
        resources: {minimums: {}, maximums: {}, defaults: {}, minimum_volume_mib: 1}};
      if (url.pathname.endsWith('/statistics')) {
        const series = {total: 0, period_total: 0, enabled: true, daily: []};
        data = {...series, owner: series};
      }
      if (url.pathname.endsWith('/intake/device-1')) {
        assert.equal(request.headers()['x-csrf-token'], 'fixture');
        device.intake_until = request.method() === 'PUT' ? now + 3600 : null;
        data = {id: device.id, intake_until: device.intake_until};
      }
      if (url.pathname.endsWith('/delegation/revoke')) app.delegate = app.delegate_until = null;
      if (url.pathname.endsWith('/start')) {
        app.state = 'running';
        app.version++;
        if (body.revision_id === app.pending?.id) {
          app.current = app.pending;
          app.pending = null;
        }
      }
      if (url.pathname.endsWith('/stop')) {
        app.state = 'stopped';
        app.version++;
      }
      return route.fulfill({json: {data}});
    });
    await page.goto('https://fixture.test/apps');
    const card = page.locator('.apps-card');
    const details = page.locator('#app-details-dialog');
    await card.waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    assert.equal(await page.getByText('CLI devices', {exact: true}).count(), 0);
    failCatalog = true;
    await page.locator('[data-nav="connection"]').click();
    const management = page.getByRole('region', {name: 'Manage connections'});
    await management.getByText('Application draft access is unavailable.').waitFor();
    await management.getByRole('button', {name: 'Create token'}).waitFor();
    await page.getByRole('heading', {name: 'Choose your assistant'}).waitFor();
    await management.getByRole('button', {name: 'Retry'}).click();
    const allow = management.getByRole('button', {name: 'Allow app drafts: Build laptop'});
    await allow.waitFor();
    assert.equal(await management.getByRole('button', {name: /Allow app drafts/}).count(), 1);
    assert.equal(await management.getByRole('button', {name: 'Revoke: Old laptop'}).count(), 0);
    await management.getByText(/Revoked/).waitFor();
    const setup = await page.getByRole('heading', {name: 'Choose your assistant'}).boundingBox();
    const controls = await management.boundingBox();
    assert.ok(controls.y + controls.height <= setup.y);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    await allow.click();
    const close = management.getByRole('button', {name: 'Close app draft intake: Build laptop'});
    await close.waitFor();
    await management.getByText(/App drafts allowed until/).waitFor();
    assert.equal(await close.evaluate(button => button === document.activeElement), true);
    await close.click();
    await allow.waitFor();
    await page.goto('https://fixture.test/apps');

    await card.getByRole('button', {name: 'Details: Fixture', exact: true}).click();
    await details.getByText('The runner could not start the application. Try again or ask the operator to check the runner.',{exact:true}).waitFor();
    await details.getByRole('tab', {name: 'Overview'}).press('End');
    const statistics = details.getByRole('tab', {name: 'Statistics'});
    assert.equal(await statistics.getAttribute('aria-selected'), 'true');
    await statistics.press('ArrowLeft');
    assert.equal(await details.getByRole('tab', {name: 'Releases'}).getAttribute('aria-selected'), 'true');
    await details.getByText('Build pending review').waitFor();
    assert.match(await details.innerText(), /Last applied release[\s\S]*sha256:old[\s\S]*Build pending review[\s\S]*sha256:new/);
    await details.getByRole('button', {name: 'Revoke update permission'}).click();
    await details.getByRole('button', {name: 'Revoke update permission'}).waitFor({state: 'detached'});
    await details.getByRole('button', {name: 'Close', exact: true}).last().click();

    assert.equal(await page.locator('#toast').evaluate(toast => getComputedStyle(toast).pointerEvents), 'none');
    await card.getByRole('button', {name: 'Start: Fixture'}).click();
    await card.getByText('Running', {exact: true}).waitFor();
    let starts = requests.filter(r => r.path.endsWith('/start'));
    assert.deepEqual(starts[0].body, {revision_id: 'old', digest: 'sha256:old', expected_version: 4});
    await card.getByRole('button', {name: 'Update ready for review'}).click();
    await details.getByLabel(/Allow this device to apply updates/).check();
    await details.getByRole('button', {name: 'Apply update'}).click();
    starts = requests.filter(r => r.path.endsWith('/start'));
    assert.equal(starts[1].body.revision_id, 'new');
    assert.equal(starts[1].body.digest, 'sha256:new');
    assert.ok(starts[1].body.allow_updates_until >= now + 7 * 86400);
    await details.getByText('Build pending review').waitFor({state: 'detached'});
    assert.equal(await details.getByRole('tab', {name: 'Releases'}).getAttribute('aria-selected'), 'true');
    await details.getByRole('button', {name: 'Close', exact: true}).last().click();
    await card.getByRole('button', {name: 'Details: Fixture', exact: true}).click();
    await details.getByRole('button', {name: 'Stop', exact: true}).click();
    await details.getByRole('button', {name: 'Close', exact: true}).last().click();
    await card.getByText('Stopped', {exact: true}).waitFor();
    assert.deepEqual(requests.filter(r => r.path.endsWith('/intake/device-1')).map(r => [r.method, r.body]), [['PUT', {}], ['DELETE', null]]);
    assert.ok(requests.some(r => r.path.endsWith('/delegation/revoke') && r.method === 'POST' && r.body === null));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
