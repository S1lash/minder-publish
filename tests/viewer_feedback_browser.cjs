const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium, webkit} = require(process.env.PUBLISH_APP_BROWSER_PLAYWRIGHT);
const web = path.resolve(__dirname, '../src/minder_publish/server/web');
const origin = 'https://viewer.test';
const start = '/p/release-review?revision=edition-one';
const publication = '/api/v1/publications/record';
const currentStateWarning = 'Could not confirm whether the change was saved. Check the current state before trying again.';
const formats = {
  '.js': 'text/javascript',
  '.json': 'application/json',
  '.css': 'text/css',
  '.svg': 'image/svg+xml',
  '.ttf': 'font/ttf',
};

async function check() {
  const engine = process.argv[2];
  const family = {chromium, webkit}[engine];
  const browser = await family.launch({executablePath: process.env['PUBLISH_APP_BROWSER_' + engine.toUpperCase()], headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 320, height: 860}});
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const material = {
      id: 'record',
      title: 'Release review',
      stable_url: origin + '/p/release-review',
      current_revision: 'edition-two',
      access: 'link',
      content_state: 'present',
      expires_at: '2034-05-01T00:00:00Z',
    };
    const revision = {available: true, kind: 'file', filename: 'review.html', content_type: 'text/html', size_bytes: 100};
    const revisions = [
      {...revision, revision_id: 'edition-one', sequence: 1, shared: true, preview_mode: 'inherit', version_url: origin + '/p/record~1'},
      {...revision, revision_id: 'edition-two', sequence: 2, current: true},
    ];
    let readsBlocked = false;
    let extensions = 0;
    let restores = 0;
    let previewChanges = 0;
    const settings = {defaults: {timezone: 'UTC', owner_auto_open: true}, ceilings: {retention_days: 36500}};
    const viewer = fs.readFileSync(path.join(web, 'viewer.html'), 'utf8').replace(
      '<body class="owner-viewer">',
      '<body class="owner-viewer" data-publication-id="record">',
    );
    await page.route(origin + '/**', async route => {
      const request = route.request();
      const url = new URL(request.url());
      const pathname = url.pathname;
      const method = request.method();
      const respond = data => route.fulfill({status: 200, json: {data}});
      if (pathname.startsWith('/static/')) {
        const file = path.join(web, pathname.slice(8));
        return route.fulfill({path: file, contentType: formats[path.extname(file)]});
      }
      if (pathname === '/api/v1/session') return respond({authenticated: true, csrf_token: 'fixture'});
      if (pathname === '/api/v1/settings') return respond(settings);
      if (pathname === publication) return readsBlocked ? route.abort() : respond(material);
      if (pathname === publication + '/revisions') {
        return respond({items: revisions, available: revisions.length, total: revisions.length, preview_default: true});
      }
      if (pathname === publication + '/extend' && method === 'POST') {
        extensions++;
        material.expires_at = '2034-05-02T00:00:00Z';
        readsBlocked = true;
        return route.abort();
      }
      if (pathname.endsWith('/sharing') && method === 'PATCH') {
        previewChanges++;
        revisions[0].preview_mode = request.postDataJSON().preview_mode;
        return route.abort();
      }
      if (pathname.endsWith('/restore') && method === 'POST') {
        assert.equal(request.postDataJSON().expected_revision, 'edition-two');
        restores++;
        material.current_revision = 'edition-three';
        revisions[1].current = false;
        revisions.push({...revision, revision_id: 'edition-three', sequence: 3, current: true});
        readsBlocked = true;
        return route.abort();
      }
      if (pathname.endsWith('/open') || url.searchParams.has('preview')) {
        return route.fulfill({contentType: 'text/html', body: '<h1>Uploaded fixture</h1>'});
      }
      if (pathname === '/p/release-review') return route.fulfill({contentType: 'text/html', body: viewer});
      return respond(null);
    });

    await page.goto(origin + start);
    const tool = page.locator('#viewer-tools');
    await tool.click();
    const drawer = page.getByRole('dialog');
    const extend = drawer.getByRole('button', {name: '+1 day', exact: true});
    await extend.click();
    const checkCurrent = drawer.getByRole('button', {name: 'Check current state'});
    await checkCurrent.waitFor();
    await drawer.getByText(currentStateWarning, {exact: true}).waitFor();
    assert.equal(await extend.isDisabled(), true);
    assert.equal(extensions, 1);
    readsBlocked = false;
    await checkCurrent.click();
    await checkCurrent.waitFor({state: 'hidden'});
    await drawer.getByText('May 2, 2034', {exact: false}).waitFor();
    assert.equal(extensions, 1, 'reading expiry must never extend it again');

    const previewControl = drawer.locator('#viewer-version-preview-mode');
    await previewControl.selectOption('off');
    await page.getByText('Link preview setting saved.', {exact: true}).waitFor();
    assert.equal(await previewControl.inputValue(), 'off');
    assert.equal(previewChanges, 1);

    await drawer.getByRole('button', {name: 'Make this version current'}).click();
    const confirmation = page.locator('#viewer-confirm');
    await confirmation.getByRole('button', {name: 'Publish this version'}).click();
    const checkVersion = confirmation.getByRole('button', {name: 'Check current state'});
    await checkVersion.waitFor();
    assert.equal(new URL(page.url()).searchParams.get('revision'), 'edition-one');
    assert.equal(restores, 1);
    readsBlocked = false;
    await checkVersion.click();
    await confirmation.waitFor({state: 'hidden'});
    assert.equal(restores, 1, 'reading history must never recreate a revision');
    assert.equal(new URL(page.url()).searchParams.get('revision'), null);
    assert.equal(await tool.locator('#viewer-version').textContent(), 'v3');
    const viewerWarning = page.locator('#viewer-error');
    await viewerWarning.waitFor();
    assert.equal(await viewerWarning.textContent(), currentStateWarning);

    assert.deepEqual(errors, []);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  } finally {
    await browser.close();
  }
}

check().catch(error => {console.error(error);process.exitCode = 1;});
