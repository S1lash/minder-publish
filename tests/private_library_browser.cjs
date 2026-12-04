// Browser regression for moving between the two library views.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const playwright = require(process.env.PUBLISH_APP_BROWSER_PLAYWRIGHT);
const engine = process.env.PUBLISH_APP_BROWSER_ENGINE || 'chromium';
const web = path.resolve(__dirname, '../src/minder_publish/server/web');
const app = {
  id:'running', name:'Release review', state:'running', version:'base-v1',
  link:{access:'private',access_version:1}, current:{id:'build', digest:'sha256:fixture'},
  open_url:'https://fixture.test/__mp/apps/running/open',
  short_url:'https://fixture.test/p/review-app',
  resources:{cpu_millis:250, memory_mib:128, storage_mib:24},
  openings:{owner:2, guests:7, started_at:'2026-10-15T00:00:00Z'},
};
const appsFixture = [
  app,
  {...app,id:'stopped',name:'Stopped app',state:'stopped',short_url:'https://fixture.test/p/stopped'},
  {...app,id:'ready',name:'Ready app',state:'stopped',current:null,pending:{id:'candidate',digest:'sha256:fixture'},short_url:'https://fixture.test/p/ready'},
  {...app,id:'busy',name:'Starting app',state:'starting',short_url:'https://fixture.test/p/starting'},
  {...app,id:'failed',name:'Failed app',state:'stopped',current:null,pending:{id:'candidate',digest:'sha256:fixture'},
    last_failure:{code:'app_health_check_failed',time:1791964800},short_url:'https://fixture.test/p/failed'},
  {...app,id:'expired',name:'Expired app',
    link:{...app.link,expires_at:Math.floor(Date.now()/1000)-86400},short_url:'https://fixture.test/p/expired'},
];
const material = {
  id:'file', title:'Release review', filename:'release-review.html', kind:'file', access:'link',
  library_status:'active', content_state:'present', size_bytes:1024, stable_url:'https://fixture.test/p/review-file',
  guest_open_count:3, owner_open_count:1,
  purge_mode:'after',purge_after_seconds:86400,metadata_policy:'keep',
};
const defaults = JSON.parse(fs.readFileSync(path.join(web,'../../defaults.json'),'utf8'));
const settings = {defaults:defaults.defaults, ceilings:defaults.ceilings, operations:defaults.operations,
  limits:{...defaults.limits, publication_count:5}, storage:{used_bytes:1024, quota_bytes:4096, reserved_bytes:0, publication_count:1}};
const capacity = {runner_available:true, capacity:{
  applications:{used:1,limit:10}, slots:{used:1,limit:2}, cpu_millis:{used:250,limit:1000},
  memory_mib:{used:128,limit:2048}, storage_mib:{used:24,limit:1536},
}};
const guestSeries = {total:7, started_at:'2026-10-15T00:00:00Z', last_opened:null,
  enabled:true,incomplete:false,period_total:3,daily:[{day:'2026-11-28',opens:3}]};
const statistics = {...guestSeries,timezone:'UTC',
  owner:{...guestSeries,total:2,period_total:1,daily:[{day:'2026-11-28',opens:1}]}};

(async () => {
  const browser = await playwright[engine].launch({executablePath:process.env[`PUBLISH_APP_BROWSER_${engine.toUpperCase()}`], headless:true});
  try {
    const page = await browser.newPage({viewport:{width:390,height:844}});
    page.setDefaultTimeout(6000);
    const ownerMarkup = fs.readFileSync(path.join(web,'index.html'),'utf8')
      .replace(/<!-- owner-usage-start -->[\s\S]*?<!-- owner-usage-end -->/,fs.readFileSync(path.join(web,'applications-capacity.html'),'utf8').trim())
      .replace('/static/capacity.css','/static/applications-capacity.css')
      .replace('<!-- owner-application-view -->',fs.readFileSync(path.join(web,'applications.html'),'utf8'))
      .replace('</head>','<link rel="stylesheet" href="/static/applications.css"></head>');
    let documents = 0;
    let appQueries = 0;
    let accessPatch;
    let rejectAccessPatch = true;
    let staleAccessPatch = false;
    let failCatalog = false;
    let holdCatalog;
    let nextStartFailure;
    let metadataWrites = 0;
    let dropMetadataResponse = false;
    let failMetadataRead = false;
    let staleCatalogMetadata = false;
    let linkFailure;
    let linkWrites = 0;
    const savedAddresses = new Map();
    let stopAttempts = 0;
    let nextDeletion;
    const deleteAttempts = [];
    const appDeletions = [];
    const uploadAttempts = [];
    let runnerAvailable = true;
    let runningSlots = 1;
    const appUsage = () => ({runner_available:runnerAvailable,capacity:{
      ...capacity.capacity,
      slots:runnerAvailable ? {used:runningSlots,limit:2} : {used:null,limit:null},
    }});
    await page.route('https://fixture.test/**', async route => {
      const {pathname} = new URL(route.request().url());
      if (['/','/apps'].includes(pathname)) {
        documents++;
        return route.fulfill({contentType:'text/html', body:ownerMarkup});
      }
      if (pathname.startsWith('/static/')) {
        const file = path.join(web,path.basename(pathname));
        const contentType = {
          '.js':'application/javascript', '.json':'application/json', '.css':'text/css',
        }[path.extname(file)];
        return fs.existsSync(file) ? route.fulfill({path:file,contentType}) : route.fulfill({status:404,body:''});
      }
      let data = {};
      if (pathname==='/api/v1/session') data={authenticated:true,application_hosting:true,csrf_token:'test'};
      if (pathname==='/api/v1/settings') data=settings;
      if (pathname==='/api/v1/publications') data={items:[material],total:1};
      if (pathname==='/api/v1/publications/file') data=material;
      if (pathname==='/api/v1/publications/file/link'||pathname==='/api/v1/apps/running/address') {
        const item = pathname.includes('/apps/') ? app : material;
        const url = item.short_url || item.stable_url;
        data={id:item.id,stable_url:url,link_name:url.split('/').at(-1),preview_mode:'inherit',preview_default:true,
          previous_links:Array.from({length:4},(_,i)=>({name:'older-link-'+i,url:'https://fixture.test/p/older-link-'+i,preview_mode:'inherit'}))};
        if (savedAddresses.has(pathname)) data=savedAddresses.get(pathname);
        if (route.request().method()==='PATCH') {
          linkWrites++;
          if (linkFailure==='occupied') {
            return route.fulfill({status:409,json:{code:'publication_exists',detail:'Internal address index mismatch'}});
          }
          assert.equal(linkFailure,'response-lost','unexpected link mutation');
          const {name}=route.request().postDataJSON();
          savedAddresses.set(pathname,{...data,link_name:name,stable_url:'https://fixture.test/p/'+name});
          return route.abort('failed');
        }
      }
      if (pathname==='/api/v1/publications/file/statistics'||pathname==='/api/v1/apps/running/statistics') data=statistics;
      if (pathname==='/api/v1/apps') {
        appQueries++;
        if (failCatalog) {
          failCatalog = false;
          return route.fulfill({status:503,json:{detail:'Synthetic catalog error'}});
        }
        const items = staleCatalogMetadata ? appsFixture.map(item => item.id === app.id
          ? {...item,name:'Release review',title:'Release review',description:'',metadata_version:0} : item) : appsFixture;
        staleCatalogMetadata = false;
        data={items,drafts:[],deletions:appDeletions,cli_devices:[],upload_limit:2048,
          usage:appUsage(),
          resources:{minimums:defaults.app_hosting.minimum_resources,maximums:defaults.app_hosting.maximum_resources,
            defaults:defaults.app_hosting.default_resources,minimum_volume_mib:defaults.app_hosting.minimum_volume_mib}};
        if (holdCatalog) {
          const {received, release} = holdCatalog;
          holdCatalog = undefined;
          const body = JSON.stringify({data});
          received();
          await release;
          return route.fulfill({contentType:'application/json',headers:{'X-Test-Delayed-Catalog':'yes'},body});
        }
      }
      if (pathname==='/api/v1/apps/running/link' && route.request().method()==='PATCH') {
        accessPatch = route.request().postDataJSON();
        if (rejectAccessPatch) return route.fulfill({status:409,json:{code:'app_access_changed'}});
        if (staleAccessPatch) {
          app.link = {...app.link, access_version:3, paused:true};
          return route.fulfill({status:409,json:{code:'app_access_changed'}});
        }
        app.link = {...app.link, expires_at:accessPatch.expires_at, access_version:2};
        failCatalog = true;
        data=app.link;
      }
      if (pathname==='/api/v1/apps/running/metadata') {
        const version = app.metadata_version ?? 0;
        if (route.request().method()==='PATCH') {
          const {title, description, expected_version} = route.request().postDataJSON();
          assert.equal(expected_version,version);
          metadataWrites++;
          Object.assign(app,{name:title,title,description,metadata_version:version+1});
          if (dropMetadataResponse) {
            dropMetadataResponse = false;
            failMetadataRead = true;
            return route.abort('failed');
          }
        } else if (failMetadataRead) {
          failMetadataRead = false;
          return route.fulfill({status:503,json:{code:'unavailable'}});
        }
        data={title:app.title,description:app.description,metadata_version:app.metadata_version};
      }
      if (/^\/api\/v1\/apps\/(stopped|ready)\/start$/.test(pathname)) {
        assert.ok(nextStartFailure, 'start was dispatched without an expected result');
        const {status, ...problem} = nextStartFailure;
        nextStartFailure = undefined;
        if (!status) return route.abort('failed');
        return route.fulfill({status,json:{...problem,detail:'Synthetic low-level diagnostic'}});
      }
      if (pathname==='/api/v1/apps/running/stop') {
        stopAttempts++;
        if (stopAttempts===1) {
          app.state = 'draining';
          return route.fulfill({status:503,json:{code:'app_runtime_stop_failed'}});
        }
        app.state = 'stopped';
        data=app;
      }
      if (/^\/api\/v1\/apps\/[^/]+$/.test(pathname) && route.request().method() === 'DELETE') {
        assert.ok(nextDeletion, 'unexpected application deletion');
        const mode = nextDeletion;
        nextDeletion = undefined;
        const id = pathname.split('/').at(-1);
        const index = appsFixture.findIndex(item => item.id === id);
        const item = appsFixture[index];
        const headers = route.request().headers();
        assert.equal(headers['x-csrf-token'], 'test');
        assert.equal(headers['x-publish-expected-version'], item.version);
        deleteAttempts.push(id);
        if (mode === 'changed') {
          item.version = 'changed-before-deletion';
          return route.fulfill({status:409,json:{code:'app_deployment_stale',detail:'Internal conflict'}});
        }
        appsFixture.splice(index, 1);
        if (mode === 'lost' || mode === 'pending') {
          appDeletions.push({id,title:item.title || item.name});
          if (mode === 'lost') return route.abort('failed');
          return route.fulfill({status:202,json:{data:{id,status:'deleting'}}});
        }
        data={id,status:'deleted'};
      }
      if (pathname.startsWith('/api/v1/apps/running/images/')) {
        uploadAttempts.push([route.request().headers()['x-publish-request-id'],route.request().headers()['x-publish-expected-version']]);
        if (uploadAttempts.length === 1) {
          app.version = 'base-v2';
          return route.fulfill({status:503,json:{detail:'Response lost after staging'}});
        }
        if (uploadAttempts.length === 2) {
          return route.fulfill({status:507,json:{code:'app_build_catalog_capacity'}});
        }
        data={id:'one-receipt'};
      }
      if (pathname==='/api/v1/apps/capacity') data=appUsage();
      return route.fulfill({headers:{'Cache-Control':'no-store'},json:{data}});
    });
    await page.goto('https://fixture.test/');
    const library = page.getByRole('navigation',{name:'Library views'});
    const apps = library.getByRole('link',{name:'Applications'});
    const materials = library.getByRole('link',{name:'Files and sites'});
    const usage = page.locator('#capacity');
    async function checkNarrowToolbar(searchbox) {
      const toolbar = await page.locator('.library-toolbar').boundingBox();
      const search = await searchbox.boundingBox();
      const status = await page.locator('#status-filter summary').boundingBox();
      assert.ok(search.width >= toolbar.width * .8, 'mobile search should use the first row');
      assert.ok(search.y + search.height < status.y, 'status should be below mobile search');
    }
    async function checkCheckboxes(scope) {
      const geometries = await scope.getByRole('checkbox').evaluateAll(controls => controls.map(control => {
        const label = control.closest('label');
        const box = control.getBoundingClientRect();
        const text = label?.querySelector('span')?.getBoundingClientRect();
        return {common:label?.classList.contains('checkbox-label') && label.firstElementChild===control,
          width:box.width,height:box.height,labelHeight:label?.getBoundingClientRect().height,
          offset:text ? Math.abs(box.top+box.height/2-text.top-text.height/2) : Infinity};
      }));
      assert.ok(geometries.length,'no checkboxes were exercised');
      for (const item of geometries) {
        assert.ok(item.common && item.width===20 && item.height===20 && item.labelHeight>=44 && item.offset<=1,
          'misaligned checkbox: '+JSON.stringify(item));
      }
    }
    async function checkLinkEditorGeometry(parent) {
      const initialViewport = page.viewportSize();
      const trigger = parent.getByRole('button',{name:'Edit link',exact:true});
      for (const size of [{width:1152,height:850},{width:320,height:640}]) {
        await page.setViewportSize(size);
        await trigger.click();
        const editor = page.getByRole('dialog',{name:'Edit link',exact:true});
        await editor.locator('[data-link-address]').waitFor();
        const disclosure = editor.getByText('Link previews in chats',{exact:true});
        const dimensions = () => editor.evaluate(element => {
          const rect = element.getBoundingClientRect();
          const footer = element.querySelector('.dialog-actions').getBoundingClientRect();
          return [rect.x,rect.y,rect.width,rect.height,footer.top,footer.bottom];
        });
        const parentScroll = () => parent.evaluate(element => element.querySelector('.dialog-body').scrollTop);
        const parentBefore = await parentScroll();
        const closed = await dimensions();
        const name = editor.locator('[name=name]');
        const original = await name.inputValue();
        await name.fill('another-link');
        await checkCheckboxes(editor);
        await name.fill(original);
        assert.deepEqual(await dimensions(),closed,'editing the name changed dialog geometry');
        await disclosure.press('Enter');
        await editor.locator('[name=preview_mode]').waitFor({state:'visible'});
        const opened = await dimensions();
        assert.deepEqual(opened,closed,'disclosure changed the dialog or footer geometry');
        assert.equal(await parentScroll(),parentBefore,'disclosure moved the parent task');
        assert.equal(await disclosure.evaluate(element=>document.activeElement===element),true);
        const body = editor.locator('.dialog-body');
        assert.equal(await body.evaluate(element => element.scrollHeight > element.clientHeight),true,'long aliases cannot scroll inside the editor');
        await disclosure.press('Enter');
        await editor.locator('[name=preview_mode]').waitFor({state:'hidden'});
        assert.deepEqual(await dimensions(),closed,'closing preview changed dialog geometry');
        if (size.width===320) {
          linkFailure='occupied';
          await name.fill('occupied-link');
          await editor.getByRole('button',{name:'Save',exact:true}).click();
          const failure=editor.locator('#publication-link-name-error');
          await failure.getByText('This link name is already in use.',{exact:true}).waitFor();
          assert.equal(await name.getAttribute('aria-invalid'),'true');
          assert.equal(await name.inputValue(),'occupied-link');
          await page.waitForFunction(()=>document.activeElement?.id==='publication-link-name');
          assert.equal(await editor.locator('[data-link-error]').isVisible(),false);
          assert.doesNotMatch(await editor.innerText(),/Internal address index mismatch/);

          linkFailure='response-lost';
          const attemptsBefore=linkWrites;
          await name.fill('reconciled-link');
          await editor.getByRole('button',{name:'Save',exact:true}).click();
          await editor.getByRole('status').filter({hasText:/^Link saved\.$/}).waitFor();
          assert.equal(await name.inputValue(),'reconciled-link');
          assert.equal(linkWrites,attemptsBefore+1);
          savedAddresses.clear();
        }
        await editor.getByRole('button',{name:'Close',exact:true}).click();
        assert.equal(await trigger.evaluate(element=>document.activeElement===element),true);
      }
      await page.setViewportSize(initialViewport);
    }
    async function checkStatistics(dialog, overview) {
      await overview.getByRole('button',{name:'View opening history',exact:true}).click();
      const tab=dialog.getByRole('tab',{name:'Statistics',exact:true});
      assert.equal(await tab.getAttribute('aria-selected'),'true');
      assert.equal(await tab.evaluate(tab=>document.activeElement===tab),true);
      await dialog.getByRole('img',{name:'Daily openings, UTC',exact:true}).waitFor();
      assert.equal(await dialog.locator('[data-statistics-series]').count(),2);
      await dialog.getByRole('button',{name:'7 days',exact:true}).click();
      await dialog.locator('[data-statistics-days="7"][aria-pressed="true"]').waitFor();
      await dialog.getByRole('button',{name:'Guests',exact:true}).click();
      assert.equal(await dialog.locator('[data-statistics-series]').count(),1);
    }
    await page.locator('#materials .material').waitFor();
    await checkNarrowToolbar(page.getByRole('searchbox',{name:'Search materials'}));
    const compactStatusLabel=await page.locator('.status-filter-label').isVisible();
    await page.locator('#status-filter summary').click();
    await page.getByRole('button',{name:'Reset filters',exact:true}).waitFor();
    const sharedLinkOptions=await page.locator('#status-filter fieldset').first().getByRole('checkbox').all();
    assert.equal(sharedLinkOptions.length,4);
    await checkCheckboxes(page.locator('#status-filter'));
    await page.locator('#status-filter summary').press('Escape');
    await page.locator('#materials').getByRole('button',{name:'Opening statistics · 4',exact:true}).click();
    assert.equal(await page.getByRole('tooltip').textContent(),'Guests 3 · You 1');
    await page.locator('#materials .material-title').click();
    const materialOpenings=page.locator('#material-pane-overview .material-opening-summary');
    await materialOpenings.getByRole('heading',{name:'Opening statistics',exact:true}).waitFor();
    assert.match(await materialOpenings.locator('.material-opening-counts').innerText(),/Guests\s+3\s+You\s+1/);
    const sharedOverview = pane => pane.locator(':scope > *').evaluateAll(blocks => blocks.slice(0,3).map(block =>
      ['publication-overview-link','publication-overview-fields','material-opening-summary'].find(name =>
        block.classList.contains(name) || block.firstElementChild?.classList.contains(name))));
    assert.deepEqual(await sharedOverview(page.locator('#material-pane-overview')),
      ['publication-overview-link','publication-overview-fields','material-opening-summary']);
    await checkLinkEditorGeometry(page.locator('#dialog'));
    await checkStatistics(page.locator('#dialog'),materialOpenings);
    await page.locator('#dialog .dialog-actions').getByRole('button',{name:'Close',exact:true}).click();
    assert.equal(await appQueries,0);
    assert.equal(await page.locator('#sidebar-navigation [aria-current="page"]').textContent(),'Library');
    await apps.click();
    await page.locator('.apps-card').first().waitFor();
    assert.equal(await apps.getAttribute('aria-current'),'page');
    assert.equal(await usage.count(),1);
    assert.equal(page.url(),'https://fixture.test/apps');
    await checkNarrowToolbar(page.getByRole('searchbox',{name:'Search applications'}));
    assert.equal(await page.locator('.status-filter-label').isVisible(),compactStatusLabel,
      'the same viewport should give both status controls the same presentation');
    assert.equal(await page.locator('.apps-card').count(),5);
    const applicationUsage = usage.locator('[data-capacity-group="applications"]');
    const slotCount = applicationUsage.locator('[data-capacity="slots"]');
    const refreshUsage = usage.getByRole('button',{name:'Refresh usage',exact:true});
    const externallyChanged = page.locator('[data-app-row="stopped"]');
    await usage.locator('summary').click();
    await applicationUsage.getByText('1 / 2',{exact:true}).waitFor();
    appsFixture[1].state = 'running';
    runningSlots = 2;
    await refreshUsage.click();
    await applicationUsage.getByText('2 / 2',{exact:true}).waitFor();
    await externallyChanged.getByRole('link',{name:'Open application: Stopped app',exact:true}).waitFor();

    appsFixture[1].state = 'stopped';
    runningSlots = 1;
    await refreshUsage.click();
    await applicationUsage.getByText('1 / 2',{exact:true}).waitFor();
    await externallyChanged.getByRole('button',{name:'Start: Stopped app',exact:true}).waitFor();

    app.runtime_unverified = true;
    runnerAvailable = false;
    await refreshUsage.click();
    await applicationUsage.getByText('Runner capacity is unavailable.',{exact:true}).waitFor();
    const unverified = page.locator('[data-app-row="running"]');
    await unverified.getByText('Current status unavailable',{exact:true}).waitFor();
    assert.equal(await unverified.getByRole('link',{name:/Open application/}).count(),0);
    assert.equal(await slotCount.textContent(),'—');
    delete app.runtime_unverified;
    runnerAvailable = true;
    await refreshUsage.click();
    await unverified.getByRole('link',{name:/Open application/}).waitFor();

    const retryCatalog = page.locator('#apps-catalog-error').getByRole('button');
    failCatalog = true;
    await refreshUsage.click();
    await retryCatalog.waitFor();
    await applicationUsage.getByText(/displayed values may be out of date/).waitFor();
    let releaseCatalog;
    const catalogReceived = new Promise(received => {
      holdCatalog = {received,release:new Promise(resolve => { releaseCatalog = resolve; })};
    });
    await refreshUsage.click();
    await catalogReceived;
    appsFixture[1].state = 'running';
    runningSlots = 2;
    await retryCatalog.press('Enter');
    await externallyChanged.getByRole('link',{name:'Open application: Stopped app',exact:true}).waitFor();
    assert.equal(await slotCount.textContent(),'2 / 2');
    const delayedCatalog = page.waitForResponse(response => response.headers()['x-test-delayed-catalog'] === 'yes');
    releaseCatalog();
    await (await delayedCatalog).finished();
    // Yield a browser frame after the older response's body has completed.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await slotCount.textContent(),'2 / 2','older catalog response overwrote newer usage');
    assert.equal(await externallyChanged.getByRole('link',{name:/Open application/}).count(),1,
      'older catalog response overwrote a newer running state');
    appsFixture[1].state = 'stopped';
    runningSlots = 1;
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await externallyChanged.getByRole('button',{name:'Start: Stopped app',exact:true}).waitFor();
    assert.equal(await slotCount.textContent(),'1 / 2');
    const actionLayout=await page.locator('.apps-card').evaluateAll(cards=>cards.map(card=>{
      const bounds=selector=>card.querySelector(selector).getBoundingClientRect();
      const copy=bounds('.apps-copy'), details=bounds('.apps-more');
      return [copy.x,details.x,details.left-copy.right];
    }));
    assert.equal(new Set(actionLayout.map(bounds=>JSON.stringify(bounds))).size,1);
    assert.ok(actionLayout[0][2]<=8,'copy and details leave a vacant action slot');
    const appDetails = page.locator('#app-details-dialog');
    const runningApp=page.locator('[data-app-row="running"]');
    await runningApp.getByRole('button',{name:'Opening statistics · 9',exact:true}).click();
    assert.equal(await page.getByRole('tooltip').textContent(),'Guests 7 · You 2');
    await runningApp.locator('.material-title').click();
    const overview=page.locator('#app-pane-overview');
    assert.deepEqual(await sharedOverview(overview),
      ['publication-overview-link','publication-overview-fields','material-opening-summary']);
    assert.ok(await overview.getByText('Link status',{exact:true}).isVisible());
    await overview.locator('.material-opening-summary').getByRole('heading',{name:'Opening statistics',exact:true}).waitFor();
    assert.match(await overview.locator('.material-opening-counts').innerText(),/Guests\s+7\s+You\s+2/);
    await checkLinkEditorGeometry(appDetails);
    const accessFooter = appDetails.locator('.dialog-actions');
    const saveAccess = accessFooter.getByRole('button',{name:'Save',exact:true});
    assert.equal(await saveAccess.getAttribute('form'),'app-metadata-form');
    const titleInput = overview.getByLabel('Title',{exact:true});
    const descriptionInput = overview.getByLabel('Description',{exact:true});
    assert.equal(await titleInput.inputValue(),'Release review');
    await titleInput.fill('Updated app title');
    await descriptionInput.fill('Owner notes');
    const visibilityRefresh = page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/apps');
    app.runtime_unverified = true;
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await (await visibilityRefresh).finished();
    await overview.locator('.apps-overview-group').getByText('Current status unavailable',{exact:true}).waitFor();
    assert.equal(await overview.getByRole('link',{name:'Open application',exact:true}).count(),0);
    assert.equal(await titleInput.inputValue(),'Updated app title');
    assert.equal(await descriptionInput.inputValue(),'Owner notes');
    delete app.runtime_unverified;
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await overview.getByRole('link',{name:'Open application',exact:true}).waitFor();
    dropMetadataResponse = true;
    await saveAccess.click();
    const checkMetadata = overview.getByRole('button',{name:'Check current state',exact:true});
    await checkMetadata.waitFor();
    assert.equal(await descriptionInput.inputValue(),'Owner notes');
    assert.ok(await saveAccess.isDisabled());
    assert.equal(await descriptionInput.getAttribute('readonly'),'');
    await checkMetadata.click();
    await appDetails.getByRole('heading',{name:'Updated app title',exact:true}).waitFor();
    assert.equal(await descriptionInput.getAttribute('readonly'),null);
    assert.equal(metadataWrites,1);
    assert.equal(await runningApp.locator('.material-title').textContent(),'Updated app title');
    assert.equal(await page.locator('#app-choice option[value="running"]').textContent(),'Updated app title');
    await appDetails.getByRole('tab',{name:'Access',exact:true}).click();
    await saveAccess.waitFor();
    assert.equal(await saveAccess.getAttribute('form'),'app-access-form');
    assert.ok(await accessFooter.getByRole('button',{name:'Close',exact:true}).isVisible());
    const expiry = appDetails.getByRole('combobox',{name:/^Expiry/});
    await expiry.click();
    await page.getByRole('option',{name:'After a number of hours',exact:true}).click();
    await appDetails.locator('[name="expiry_hours"]').fill('1.23456');
    assert.ok(await appDetails.getByRole('button',{name:'Pause access',exact:true}).isDisabled());
    staleCatalogMetadata = true;
    await saveAccess.focus();
    await saveAccess.press('Enter');
    await appDetails.getByRole('alert').filter({hasText:'Access settings changed. Review the saved settings before trying again.'}).waitFor();
    assert.equal(await appDetails.locator('[name="expiry_hours"]').inputValue(),'1.23456');
    assert.equal(await saveAccess.evaluate(control=>control===document.activeElement),true);
    await page.waitForFunction(() => !document.querySelector('[data-app-save]').hasAttribute('aria-disabled'));
    assert.ok(await appDetails.getByRole('heading',{name:'Updated app title',exact:true}).isVisible());
    await appDetails.getByRole('tab',{name:'Overview',exact:true}).click();
    assert.equal(await descriptionInput.inputValue(),'Owner notes');
    await titleInput.fill('Release review');
    await descriptionInput.fill('');
    await saveAccess.click();
    await appDetails.getByRole('heading',{name:'Release review',exact:true}).waitFor();
    await appDetails.getByRole('tab',{name:'Access',exact:true}).click();
    await saveAccess.focus();
    rejectAccessPatch = false;
    await saveAccess.press('Enter');
    const saved = accessFooter.getByText('Saved.',{exact:true});
    await saved.waitFor();
    const [savedBox,closeBox] = await Promise.all([
      saved.boundingBox(), accessFooter.getByRole('button',{name:'Close',exact:true}).boundingBox(),
    ]);
    assert.ok(savedBox.x+savedBox.width <= closeBox.x);
    assert.equal(accessPatch.access,'private');
    assert.equal(accessPatch.expected_version,1);
    assert.ok(Number.isInteger(accessPatch.expires_at));
    await page.locator('#apps-catalog-error').waitFor();
    assert.equal(await appDetails.getByRole('alert').filter({hasText:'Synthetic catalog error'}).count(),0);
    assert.equal(await saveAccess.evaluate(control=>control===document.activeElement),true);
    await appDetails.getByRole('tab',{name:'Overview',exact:true}).click();
    assert.equal(await saveAccess.getAttribute('form'),'app-metadata-form');
    await checkStatistics(appDetails,overview);
    await page.getByRole('tab',{name:'Statistics',exact:true}).press('Escape');
    await overview.waitFor({state:'hidden'});
    await page.locator('#apps-catalog-error').getByRole('button',{name:'Retry'}).click();
    await page.locator('#apps-catalog-error').waitFor({state:'hidden'});
    await runningApp.locator('.material-title').click();
    await appDetails.getByRole('tab',{name:'Access',exact:true}).click();
    await expiry.click();
    await page.getByRole('option',{name:'After a number of hours',exact:true}).click();
    await appDetails.locator('[name="expiry_hours"]').fill('1.5');
    staleAccessPatch = true;
    await saveAccess.click();
    await appDetails.getByText('Access settings changed. Discard your edits to load the saved settings.',{exact:true}).waitFor();
    assert.equal(await appDetails.locator('[name="expiry_hours"]').inputValue(),'1.5');
    assert.ok(await saveAccess.isDisabled());
    await appDetails.getByRole('button',{name:'Discard changes',exact:true}).click();
    assert.ok(await appDetails.getByRole('button',{name:'Resume access',exact:true}).isVisible());
    await accessFooter.getByRole('button',{name:'Close',exact:true}).click();
    const stage = page.locator('#app-stage-dialog');
    for (const width of [320, 900]) {
      await page.setViewportSize({width,height:844});
      await page.locator('#create-application').click();
      const storage = stage.locator('input[name="storage_mib"]');
      const memory = stage.locator('input[name="memory_mib"]');
      const access = stage.getByRole('combobox',{name:/^Access/});
      const [storageBox,memoryBox,accessBox] = await Promise.all([storage.boundingBox(),memory.boundingBox(),access.boundingBox()]);
      assert.equal(storageBox.height,memoryBox.height,'storage field must keep the normal field height');
      if (width>420) assert.ok(Math.abs(storageBox.y-accessBox.y)<=2,'storage and access controls must align');
      assert.equal(await stage.locator('.dialog-body').evaluate(e=>e.scrollWidth>e.clientWidth),false);
      await stage.getByRole('button',{name:'Cancel',exact:true}).click();
    }
    await page.setViewportSize({width:390,height:844});
    await page.locator('#create-application').click();
    await stage.getByRole('combobox',{name:/^Application/}).click();
    await page.getByRole('option',{name:'Release review',exact:true}).click();
    await stage.locator('input[type=file]').setInputFiles({name:'app.tar',mimeType:'application/x-tar',buffer:Buffer.from('synthetic image')});
    const upload = stage.getByRole('button',{name:'Upload build',exact:true});
    await upload.click();
    await stage.getByText('The build upload could not be confirmed. Retry with the same archive.',{exact:true}).waitFor();
    await upload.click();
    await stage.getByText('The build catalog is full. Ask the operator to review retained builds.',{exact:true}).waitFor();
    await upload.click();
    await stage.waitFor({state:'hidden'});
    assert.equal(uploadAttempts.length,3);
    assert.deepEqual(uploadAttempts[1],uploadAttempts[0]);
    assert.deepEqual(uploadAttempts[2],uploadAttempts[0]);
    assert.equal(uploadAttempts[0][1],'base-v1');
    await page.locator('#status-filter summary').click();
    const appLinkOptions=page.locator('#status-filter fieldset').first();
    assert.equal(await appLinkOptions.getByRole('checkbox').count(),3);
    await checkCheckboxes(page.locator('#status-filter'));
    assert.equal(await appLinkOptions.getByRole('checkbox',{name:'Available',exact:true}).isChecked(),true);
    assert.equal(await appLinkOptions.getByRole('checkbox',{name:'Paused',exact:true}).isChecked(),true);
    assert.equal(await appLinkOptions.getByRole('checkbox',{name:'Expired',exact:true}).isChecked(),false);
    await appLinkOptions.getByRole('checkbox',{name:'Expired',exact:true}).check();
    const expiredApp = page.locator('[data-app-row="expired"]');
    const startableApp = page.locator('[data-app-row="stopped"]');
    assert.equal(await expiredApp.count(),1);
    assert.equal(await expiredApp.locator('.apps-primary').count(),0);
    assert.equal(await startableApp.locator('.apps-primary').textContent(),'Start');
    for (const width of [1440, 980, 390, 320]) {
      await page.setViewportSize({width,height:844});
      for (const control of ['.apps-copy','.apps-more']) {
        const expiredBox = await expiredApp.locator(control).boundingBox();
        const startableBox = await startableApp.locator(control).boundingBox();
        assert.ok(Math.abs(expiredBox.x - startableBox.x) <= 1, `Expired moved ${control} at ${width}px`);
        assert.ok(expiredBox.x + expiredBox.width <= width, `Control overflows at ${width}px`);
      }
    }
    await page.setViewportSize({width:390,height:844});
    await page.getByRole('button',{name:'Reset filters',exact:true}).click();
    assert.equal(await page.locator('[data-app-row="expired"]').count(),0);
    await page.getByRole('checkbox',{name:'Running',exact:true}).check();
    await page.getByRole('checkbox',{name:'Stopped',exact:true}).check();
    assert.deepEqual(await page.locator('.apps-card').evaluateAll(cards=>cards.map(card=>card.dataset.appRow)),['running','stopped']);
    assert.equal(await page.locator('.status-filter-count').textContent(),'4');
    await page.getByRole('button',{name:'Reset filters',exact:true}).click();
    assert.equal(await page.locator('.apps-card').count(),5);
    await page.getByRole('checkbox',{name:'Start failed',exact:true}).check();
    assert.deepEqual(await page.locator('.apps-card').evaluateAll(cards=>cards.map(card=>card.dataset.appRow)),['failed']);
    await page.getByRole('button',{name:'Reset filters',exact:true}).click();
    await page.getByRole('checkbox',{name:'Running',exact:true}).check();
    await page.locator('#status-filter summary').press('Escape');
    await page.getByRole('searchbox',{name:'Search applications'}).fill('review-app');
    await page.getByRole('button',{name:'Grid',exact:true}).click();
    await page.locator('#apps-list.grid .apps-card').waitFor();
    await materials.click();
    await page.locator('#materials.grid .material').waitFor();
    assert.equal(await materials.getAttribute('aria-current'),'page');
    assert.equal(await usage.count(),1);
    assert.equal(documents,1,'switching views reloaded the cabinet');
    await page.goBack();
    await page.locator('#apps-list.grid .apps-card').waitFor();
    assert.equal(await page.getByRole('searchbox',{name:'Search applications'}).getAttribute('value'),'review-app');
    await page.locator('#status-filter summary').click();
    assert.equal(await page.getByRole('checkbox',{name:'Running',exact:true}).getAttribute('checked'),'');
    await page.locator('#status-filter summary').press('Escape');
    await usage.locator('summary').click();
    await usage.getByText('Running slots · 50% of limit',{exact:true}).waitFor();
    await usage.getByText('Storage in use · 25% of limit',{exact:true}).waitFor();
    assert.equal(await page.locator('#sidebar-navigation a[href="/apps"]').count(),0);
    await page.reload();
    await page.locator('.apps-card').first().waitFor();
    assert.equal(await apps.getAttribute('aria-current'),'page','direct /apps did not select Applications');
    await page.setViewportSize({width:320,height:844});
    await page.getByRole('button',{name:'Settings',exact:true}).click();
    const appSettings = page.locator('#application-settings');
    await appSettings.getByRole('heading',{name:'Applications',exact:true}).waitFor();
    assert.equal(await appSettings.locator('input, select').count(),0);
    const runnerStatus = appSettings.getByRole('status',{name:'Application runner',exact:true});
    await runnerStatus.filter({hasText:/^Available$/}).waitFor();
    await appSettings.getByRole('button',{name:'View usage',exact:true}).click();
    assert.equal(await usage.evaluate(element=>element.open),true);
    assert.equal(await usage.locator('summary').evaluate(element=>document.activeElement===element),true);
    runnerAvailable = false;
    await usage.getByRole('button',{name:'Refresh usage',exact:true}).click();
    await runnerStatus.filter({hasText:/^Runner capacity is unavailable\.$/}).waitFor();
    runnerAvailable = true;
    await page.goto('https://fixture.test/apps',{waitUntil:'domcontentloaded'});
    await page.locator('.apps-card').first().waitFor();
    const start = page.getByRole('button',{name:'Start: Stopped app',exact:true});
    const rowAlert = page.locator('[data-app-row="stopped"] .apps-row-feedback');
    const catalogAlert = page.locator('#apps-error');
    const slotLimitMessage = 'The limit is 2 running at a time. Stop a running application to start another.';
    nextStartFailure = {status:507,code:'app_runtime_capacity',field:'slots',limit:2};
    await start.press('Enter');
    const dismissNotice = rowAlert.getByRole('button',{name:'Dismiss message',exact:true});
    await dismissNotice.waitFor();
    await dismissNotice.press('Enter');
    await rowAlert.waitFor({state:'detached'});
    assert.equal(await start.getAttribute('aria-describedby'),null);
    assert.equal(await start.evaluate(element=>element===document.activeElement),true);
    await page.getByRole('button',{name:'Grid',exact:true}).click();
    assert.equal(await rowAlert.count(),0,'dismissed feedback returns on layout change');
    await page.getByRole('button',{name:'List',exact:true}).click();
    const runtimeErrors = [
      [{status:507,code:'app_runtime_capacity',field:'slots',limit:2}, slotLimitMessage],
      [{status:507,code:'app_runtime_capacity',field:'cpu_millis',limit:1000}, /not enough CPU.*1,000 millicores total/],
      [{status:507,code:'app_runtime_capacity',field:'memory_mib',limit:2048}, /not enough memory.*2,048 MiB total/],
      [{status:507,code:'app_runtime_capacity',field:'storage_mib',limit:1536}, /persistent storage.*1,536 MiB total.*Review storage in Usage/],
      [{status:507,code:'app_runtime_capacity',field:'storage_mib'}, /not enough persistent storage.*Review storage in Usage/],
      [{status:507,code:'app_runtime_capacity'}, /not enough capacity.*Open Usage/],
      [{status:503,code:'app_runner_unavailable'}, /Could not confirm the application’s state.*Check its status/],
      [{status:409,code:'app_deployment_stale'}, /Review the current release and try again/],
      [{status:409,code:'app_transition_pending'}, /Wait for it to finish/],
      [{}, /Could not confirm the application’s state.*Check its status/],
    ];
    for (const [problem, message] of runtimeErrors) {
      nextStartFailure = problem;
      await start.focus();
      await start.press('Enter');
      await rowAlert.waitFor();
      const alertText = await rowAlert.textContent();
      if (typeof message === 'string') {
        assert.match(alertText,new RegExp('^' + message.replaceAll('.', '\\.') + 'View running applications$'));
        await rowAlert.getByRole('button',{name:'View running applications'}).click();
        assert.deepEqual(await page.locator('.apps-card').evaluateAll(cards=>cards.map(card=>card.dataset.appRow)),['running','expired']);
        await page.locator('#status-filter summary').click();
        await page.getByRole('button',{name:'Reset filters',exact:true}).click();
        await page.locator('#status-filter summary').press('Escape');
      } else assert.match(alertText,message);
      if (!problem.status || problem.status === 503) {
        assert.equal(await rowAlert.getByRole('button',{name:'Dismiss message'}).count(),0);
        assert.ok(await rowAlert.getByRole('button',{name:'Check current state'}).isVisible());
      }
      assert.doesNotMatch(alertText,/^Stopped app · /);
      assert.equal(await catalogAlert.isVisible(),false);
      assert.doesNotMatch(alertText,/Synthetic low-level diagnostic|app_runner_unavailable/);
      if (typeof message !== 'string') {
        await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Start: Stopped app'
          && !document.activeElement.hasAttribute('aria-disabled'));
      }
      assert.equal(nextStartFailure,undefined);
    }
    await page.getByRole('button',{name:'Review: Ready app',exact:true}).click();
    nextStartFailure = {status:507,code:'app_runtime_capacity',field:'slots',limit:2};
    await appDetails.getByRole('button',{name:'Approve and start',exact:true}).click();
    const detailsAlert = appDetails.locator('#app-details-error');
    await detailsAlert.waitFor();
    assert.equal(await detailsAlert.textContent(),slotLimitMessage);
    assert.equal(await catalogAlert.isVisible(),false);
    await appDetails.locator('.dialog-actions').getByRole('button',{name:'Close',exact:true}).click();
    await page.locator('[data-app-row="failed"] .material-title').click();
    await appDetails.getByText('The application did not become ready.',{exact:false}).waitFor();
    assert.doesNotMatch(await appDetails.innerText(),/app_health_check_failed/);
    await appDetails.locator('.dialog-actions').getByRole('button',{name:'Close',exact:true}).click();
    await runningApp.locator('.material-title').click();
    await appDetails.getByRole('button',{name:'Stop',exact:true}).click();
    await appDetails.locator('#app-details-error').filter({hasText:/could not confirm that the application stopped/}).waitFor();
    const retryStop = appDetails.getByRole('button',{name:'Retry stop',exact:true});
    await retryStop.waitFor();
    await retryStop.click();
    await appDetails.getByRole('button',{name:'Start',exact:true}).waitFor();
    assert.equal(stopAttempts,2);
    assert.equal(await appDetails.locator('#app-details-error').isVisible(),false);
    await appDetails.locator('.dialog-actions').getByRole('button',{name:'Close',exact:true}).click();

    const confirm = page.getByRole('dialog',{name:'Delete application',exact:true});
    const confirmButton = confirm.getByRole('button',{name:'Delete application',exact:true});
    const progress = page.locator('#app-deletions');
    const checkProgress = progress.getByRole('button',{name:'Check progress',exact:true});
    const deletionControl = appDetails.getByRole('button',{name:'Delete application',exact:true});
    await runningApp.locator('.material-title').click();
    await appDetails.getByRole('tab',{name:'Access',exact:true}).click();
    await deletionControl.click();
    const title = app.title || app.name;
    assert.ok((await confirm.innerText()).includes(title));
    await confirm.getByText(/Backups may still contain copies/).waitFor();
    await confirm.getByRole('button',{name:'Cancel',exact:true}).click();
    await page.waitForFunction(() => document.activeElement?.textContent === 'Delete application');
    assert.deepEqual(deleteAttempts, []);

    nextDeletion = 'changed';
    await deletionControl.click();
    await confirmButton.click();
    await confirm.getByText(/This application changed/).waitFor();
    assert.equal(await confirmButton.isDisabled(), true);
    await confirm.getByRole('button',{name:'Check current state',exact:true}).click();
    await confirm.waitFor({state:'hidden'});
    assert.equal(await appDetails.isVisible(), true);

    nextDeletion = 'lost';
    await deletionControl.click();
    await confirmButton.click();
    await confirm.getByText(/Could not confirm deletion/).waitFor();
    await confirm.getByRole('button',{name:'Check current state',exact:true}).click();
    await confirm.waitFor({state:'hidden'});
    await appDetails.waitFor({state:'hidden'});
    await progress.getByText(title,{exact:true}).waitFor();
    assert.equal(await runningApp.count(), 0);
    await page.reload();
    await progress.getByText(title,{exact:true}).waitFor();
    appDeletions.length = 0;
    await checkProgress.click();
    await progress.waitFor({state:'hidden'});
    await page.getByText('Application cleanup complete.',{exact:true}).waitFor();
    assert.deepEqual(deleteAttempts, ['running', 'running']);

    nextDeletion = 'pending';
    await page.locator('[data-app-row="ready"] .material-title').click();
    await appDetails.getByRole('tab',{name:'Access',exact:true}).click();
    await deletionControl.click();
    await confirmButton.click();
    await confirm.waitFor({state:'hidden'});
    await appDetails.waitFor({state:'hidden'});
    await progress.getByText('Ready app',{exact:true}).waitFor();
    assert.equal(await page.locator('[data-app-row="ready"]').count(), 0);

    nextDeletion = 'completed';
    await startableApp.locator('.material-title').click();
    await appDetails.getByRole('tab',{name:'Access',exact:true}).click();
    await deletionControl.click();
    await confirmButton.click();
    await confirm.waitFor({state:'hidden'});
    await appDetails.waitFor({state:'hidden'});
    await page.getByText('Application deleted.',{exact:true}).waitFor();
    assert.equal(await startableApp.count(), 0);
    assert.deepEqual(deleteAttempts, ['running', 'running', 'ready', 'stopped']);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
