const assert = require('node:assert/strict');
const fs = require('node:fs');
const net = require('node:net');

const scenario = JSON.parse(fs.readFileSync(0, 'utf8'));
const { chromium, webkit } = require(scenario.playwright);
const control = scenario.control;
const app = scenario.app;
const landing = app + '/welcome?source=app';
const browserEngine = { chromium, webkit }[scenario.engine];
const commit = { waitUntil: 'commit' };

// Keep HTTPS, exact origins, Fetch Metadata and native cookies in the browser.
// The proxy connects only these disposable test authorities to the TLS fixture.
const authorities = new Set([control, app].map(origin => {
    const url = new URL(origin);
    return `${url.hostname}:${url.port || '443'}`;
}));
const proxy = net.createServer(socket => {
    socket.on('error', () => socket.destroy());
    let request = '';
    function connect(chunk) {
        request += chunk.toString();
        if (request.length > 8192) return socket.destroy();
        if (!request.includes('\r\n\r\n')) return;
        socket.off('data', connect);
        const [, authority] = /^CONNECT (\S+) HTTP\/1\.[01]\r\n/.exec(request) || [];
        if (!authorities.has(authority)) return socket.end('HTTP/1.1 403 Forbidden\r\n\r\n');
        const upstream = net.connect(scenario.port, '127.0.0.1');
        upstream.on('error', () => socket.destroy());
        socket.on('close', () => upstream.destroy());
        upstream.once('connect', () => {
            socket.write('HTTP/1.1 200 Connection Established\r\n\r\n');
            socket.pipe(upstream).pipe(socket);
        });
    }
    socket.on('data', connect);
});

async function assertLanding(page, navigate) {
    const [response] = await Promise.all([
        page.waitForResponse(response => response.url() === landing && response.request().isNavigationRequest()),
        navigate(),
    ]);
    if (response.status() !== 200) assert.equal(response.status(), 200, await response.text());
    await page.waitForURL(landing, commit);
    assert.equal(await page.locator('h1').innerText(), 'Application');
}

async function openWithPassword(page, short, tryWrongPassword) {
    assert.equal((await page.goto(short, commit)).status(), 200);
    assert.equal(await page.locator('.system-card h1').innerText(), 'Password-protected');
    assert.equal(await page.locator('.password-hint').innerText(), '<em>Sample & clue</em>');
    const password = page.getByLabel('Password');
    const submit = page.getByRole('button', { name: 'Open', exact: true });
    if (tryWrongPassword) {
        await password.fill('wrong');
        const [denied] = await Promise.all([
            page.waitForResponse(response => response.url() === short && response.request().method() === 'POST'),
            submit.click(),
        ]);
        assert.equal(denied.status(), 401);
        assert.equal(await page.getByRole('alert').innerText(), 'Incorrect material password. Try again.');
        assert.equal(await password.getAttribute('aria-invalid'), 'true');
    }
    await password.fill('synthetic app password');
    if (tryWrongPassword) {
        await page.getByRole('alert').waitFor({state:'hidden'});
        assert.equal(await password.getAttribute('aria-invalid'), null);
        assert.equal(await password.getAttribute('aria-describedby'), 'password-hint');
    }
    await assertLanding(page, () => submit.click());
}

async function main() {
    await new Promise(resolve => proxy.listen(0, '127.0.0.1', resolve));
    const browser = await browserEngine.launch({
        ...(scenario.executable ? { executablePath: scenario.executable } : {}),
        headless: true,
        timeout: 10000,
        proxy: { server: `http://127.0.0.1:${proxy.address().port}` },
    });
    try {
        // Keep the unauthenticated probe independent from the browser session
        // under test. It must not leave the first app-origin page negotiating
        // its document target while the same tab starts at the control origin.
        const anonymous = await browser.newContext({ ignoreHTTPSErrors: true });
        try {
            const direct = await anonymous.newPage();
            direct.setDefaultTimeout(12000);
            assert.equal((await direct.goto(app + '/', { waitUntil: 'load' })).status(), 401);
            assert.equal(await direct.locator('.system-card h1').innerText(), 'This link is unavailable.');
            assert.equal(await direct.getByRole('link', { name: 'Sign in' }).count(), 0);
            assert.equal(await direct.getByRole('link', { name: 'Back to the homepage' }).getAttribute('href'), control + '/');
        } finally {
            await anonymous.close();
        }

        const context = await browser.newContext({ ignoreHTTPSErrors: true });
        const page = await context.newPage();
        page.setDefaultTimeout(12000);
        page.on('response', response => {
            if (response.request().isNavigationRequest()) console.error(response.status(), response.url());
        });

        const previous = control + '/p/previous-demo';
        const current = control + '/p/synthetic-demo';
        if (scenario.mode === 'password') {
            await openWithPassword(page, previous, true);
            await openWithPassword(page, current, false);
            const guestCookies = await context.cookies(app);
            const owner = await browser.newContext({ignoreHTTPSErrors: true});
            try {
                await owner.addCookies([{ ...scenario.ownerCookie, url: control, secure: true, httpOnly: true }]);
                const ownerPage = await owner.newPage();
                ownerPage.setDefaultTimeout(12000);
                for (const short of [previous, current]) await assertLanding(ownerPage, () => ownerPage.goto(short, commit));
                assert.notDeepEqual(await owner.cookies(app), guestCookies);
                assert.deepEqual(await context.cookies(app), guestCookies);
            } finally {
                await owner.close();
            }
        } else if (scenario.mode === 'private') {
            for (const short of [previous, current]) {
                assert.equal((await page.goto(short, commit)).status(), 404);
                assert.equal(await page.locator('.system-card h1').innerText(), 'This link is unavailable.');
                const signIn = new URL(await page.getByRole('link', { name: 'Sign in' }).getAttribute('href'), control);
                assert.equal(signIn.searchParams.get('return_to'), new URL(short).pathname);
            }
            await context.addCookies([{ ...scenario.ownerCookie, url: control, secure: true, httpOnly: true }]);
            for (const short of [previous, current]) await assertLanding(page, () => page.goto(short, commit));
        } else {
            for (const short of [previous, current]) await assertLanding(page, () => page.goto(short, commit));
        }

        assert.equal(await page.evaluate(async () => (await fetch('/asset.js')).text()), 'app payload');
        assert.equal((await page.reload(commit)).status(), 200);
        const cookies = await context.cookies(app);
        const appCookie = cookies.find(cookie => cookie.name === '__Host-mp-app');
        assert.equal(appCookie.domain, new URL(app).hostname);
        assert.ok(appCookie.secure && appCookie.httpOnly);
    } finally {
        await browser.close();
    }
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
}).finally(() => proxy.close());
