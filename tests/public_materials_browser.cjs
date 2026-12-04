const assert = require('node:assert/strict');
const {chromium} = require(process.env.PUBLISH_APP_BROWSER_PLAYWRIGHT);

async function check() {
  const root = process.argv[2];
  const browser = await chromium.launch({
    executablePath: process.env.PUBLISH_APP_BROWSER_CHROMIUM,
    headless: true,
    args: ['--no-proxy-server'],
  });
  try {
    const page = await browser.newPage({viewport: {width: 390, height: 844}});
    const privateRequests = [];
    const errors = [];
    page.setDefaultTimeout(6000);
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', request => {
      const {pathname} = new URL(request.url());
      if (/^\/(?:apps(?:\/|$)|api\/v1\/apps(?:\/|$)|static\/applications[.-])/.test(pathname)) {
        privateRequests.push(pathname);
      }
    });

    await page.goto(root);
    await page.getByRole('heading', {name: 'Shared files and sites'}).waitFor();
    assert.equal(await page.locator('#capacity').isVisible(), false);
    assert.equal(await page.locator('#applications-view, #create-application').count(), 0);

    await page.goto(root + '/login?return_to=%2Fapps');
    await page.getByLabel('Username').fill('owner');
    await page.getByLabel('Password', {exact: true}).fill('a long test passphrase');
    await page.getByRole('button', {name: 'Sign in', exact: true}).click();
    await page.getByRole('heading', {name: 'Materials', exact: true}).waitFor();
    assert.equal(new URL(page.url()).pathname, '/');
    assert.equal(await page.getByRole('navigation', {name: 'Library views'}).count(), 0);

    const usage = page.locator('#capacity');
    await usage.locator('summary').click();
    await usage.getByRole('heading', {name: 'Capacity'}).waitFor();
    await usage.getByText('Storage in use', {exact: true}).waitFor();
    assert.match(await usage.locator('summary').getAttribute('aria-label'), /% Usage$/);
    assert.equal(await usage.locator('[data-capacity-group="applications"]').count(), 0);
    await usage.getByRole('button', {name: 'Refresh usage'}).click();
    await usage.locator('summary').press('Escape');
    assert.equal(await usage.evaluate(element => element.open), false);

    const {data: session} = await (await page.request.get(root + '/api/v1/session')).json();
    const jsonHeaders = {Origin: root, 'X-CSRF-Token': session.csrf_token};
    const body = '<h1>Shared off-profile fixture</h1>';
    const prepared = await page.request.post(root + '/api/v1/uploads', {
      headers: jsonHeaders,
      data: {filename: 'fixture.html', size_bytes: Buffer.byteLength(body), kind: 'file',
        title: 'Stock test', access: 'link', key: 'apps', supports_link_names: true},
    });
    assert.equal(prepared.status(), 201, await prepared.text());
    const {data: plan} = await prepared.json();
    const transferred = await page.request.put(root + '/api/v1/uploads/' + plan.id + '/content', {
      headers: {...jsonHeaders, 'Content-Type': 'application/octet-stream'}, data: body,
    });
    assert.equal(transferred.status(), 200, await transferred.text());
    const committed = await page.request.post(root + '/api/v1/uploads/' + plan.id + '/commit', {headers: jsonHeaders});
    assert.equal(committed.status(), 200, await committed.text());
    const {data: material} = await committed.json();

    await page.reload();
    const card = page.locator('article.material').filter({hasText: 'Stock test'});
    await card.waitFor();
    await page.getByRole('button', {name: 'Grid', exact: true}).click();
    assert.equal(await page.locator('#materials').evaluate(element => element.classList.contains('grid')), true);
    await page.getByRole('button', {name: 'List', exact: true}).click();
    assert.equal(await page.locator('#materials').evaluate(element => element.classList.contains('list')), true);
    await page.getByRole('button', {name: 'Sites', exact: true}).click();
    await card.waitFor({state: 'detached'});
    await page.getByRole('button', {name: 'All', exact: true}).click();
    await card.locator('.material-title').click();
    const details = page.getByRole('dialog');
    await details.getByRole('tab', {name: 'Statistics'}).click();
    await details.getByRole('heading', {name: 'Opening statistics'}).waitFor();
    await details.getByRole('button', {name: 'Close', exact: true}).last().click();

    await page.getByRole('button', {name: 'Settings', exact: true}).click();
    await page.locator('#settings-form').waitFor();
    assert.equal(await page.getByText('Application capacity', {exact: true}).count(), 0);
    assert.equal(await page.locator('#application-settings').count(), 0);
    await page.getByRole('button', {name: 'Connection', exact: true}).click();
    await page.getByRole('heading', {name: 'Choose your assistant'}).waitFor();
    const management = page.locator('details.connection-management');
    assert.equal(await management.evaluate(element => element.open), false);
    await management.locator('summary').click();
    await management.getByRole('heading', {name: 'Device tokens'}).waitFor();
    assert.equal(await management.getByText(/app draft/i).count(), 0);
    assert.equal(await page.getByRole('button', {name: 'Codex', exact: false}).count(), 1);
    assert.deepEqual(privateRequests, []);
    assert.deepEqual(errors, []);

    const guest = await browser.newPage();
    const legacy = await guest.request.get(root + '/apps', {maxRedirects: 0});
    assert.equal(legacy.status(), 303);
    assert.equal(legacy.headers().location, material.stable_url);
    await guest.goto(material.stable_url);
    await guest.locator('body').getByText('Shared off-profile fixture', {exact: true}).waitFor();
  } finally {
    await browser.close();
  }
}

check().catch(error => {console.error(error); process.exitCode = 1;});
