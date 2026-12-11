const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const axe = require('axe-core');

const origin = new URL(process.env.QA_ORIGIN || 'http://127.0.0.1:4180');
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(origin.hostname), 'Auth QA requires loopback');
const out = path.resolve(process.env.AUTH_QA_OUTPUT || path.join(__dirname, '../artifacts/integrated-auth'));
const locales = [
  ['it', '/accedi/', '/registrati/', 'Assistenza clienti'],
  ['en', '/en/login/', '/en/signup/', 'AI customer support'],
  ['es', '/es/iniciar-sesion/', '/es/registro/', 'Atención al cliente'],
  ['fr', '/fr/connexion/', '/fr/inscription/', 'Service client'],
  ['de', '/de/anmelden/', '/de/registrieren/', 'Kundenservice'],
];
const devices = [
  ['desktop', 1440, 900],
  ['tablet', 820, 1180],
  ['mobile', 390, 844],
  ['narrow', 320, 780],
];

async function auditAccessibility(page) {
  await page.evaluate(axe.source);
  const violations = await page.evaluate(async () => {
    const result = await window.axe.run(document, {
      runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'],
    });
    return result.violations.map(({ id, nodes }) => ({ id, targets: nodes.map(({ target }) => target) }));
  });
  assert.deepEqual(violations, [], page.url());
}

async function openPage(page, route) {
  const response = await page.goto(new URL(route, origin).href);
  assert.equal(response.status(), 200, route);
  const csp = response.headers()['content-security-policy'];
  assert.match(csp, /script-src 'self';.*connect-src 'self';.*frame-ancestors 'none'; form-action 'self'/);
  await page.evaluate(() => document.fonts.ready);
  assert.ok(await page.evaluate(() => Array.from(document.fonts).filter(font => font.status === 'loaded').length >= 2), route);
}

async function expectVisible(page, selector, visible = true) {
  await page.locator(selector).waitFor({ state: visible ? 'visible' : 'hidden' });
}

async function checkFlows(page) {
  await openPage(page, '/accedi/?errore=google');
  await expectVisible(page, '#accedi-error.visible');
  await page.locator('#accesso-save').click();
  assert.equal(await page.locator('#accesso-email').getAttribute('aria-invalid'), 'true');
  await expectVisible(page, '#accesso-error');
  await page.locator('#accesso-email').fill('qa@example.invalid');
  await page.locator('#accesso-password').fill('Synthetic9!');
  await page.locator('#accesso-save').click();
  await page.getByText('Synthetic login error', { exact: true }).waitFor();

  await page.locator('#forgot-link').click();
  await expectVisible(page, '#form-login', false);
  await expectVisible(page, '#google-btn', false);
  await expectVisible(page, '#form-recover');
  assert.equal(await page.locator('#recover-email').evaluate(field => field === document.activeElement), true);
  await page.locator('#recover-email').fill('qa@example.invalid');
  await page.locator('#recover-save').click();
  await page.getByText('Synthetic recovery sent', { exact: true }).waitFor();

  await openPage(page, '/accedi/#access_token=synthetic-qa&type=recovery');
  assert.equal(new URL(page.url()).hash, '');
  await expectVisible(page, '#form-reset');
  await expectVisible(page, '#google-btn', false);
  await page.locator('#reset-password').fill('Synthetic9!');
  await page.locator('#reset-save').click();
  await expectVisible(page, '#form-login');
  await expectVisible(page, '#form-reset', false);

  await openPage(page, '/registrati/?next=%2Fapp%2Foverview');
  await page.locator('#reg-nome').fill('Synthetic QA');
  await page.locator('#reg-email').fill('qa@example.invalid');
  await page.locator('#reg-password').fill('Synthetic9!');
  assert.equal(await page.locator('#password-rules .done').count(), 4);
  await page.locator('#reg-termini').check();
  await page.locator('#register-save').click();
  await expectVisible(page, '#register-success');
  assert.equal(await page.locator('#register-success').evaluate(status => status === document.activeElement), true);
  assert.equal(await page.locator('#success-login-link').getAttribute('href'), '/accedi/?next=%2Fapp%2Foverview');
}

async function run() {
  await fs.mkdir(out, { recursive: true });
  const browser = await chromium.launch();
  const unexpected = [];
  const calls = [];
  const mock = {
    '/api/auth/login': [401, { detail: 'Synthetic login error' }],
    '/api/auth/recover': [200, { message: 'Synthetic recovery sent' }],
    '/api/auth/reset': [200, {}],
    '/api/auth/register': [200, {}],
  };

  try {
    for (const [device, width, height] of devices) {
      const context = await browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce' });
      await context.route('**/*', route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin === origin.origin && request.method() === 'POST' && Object.hasOwn(mock, url.pathname)) {
          calls.push(url.pathname);
          const [status, json] = mock[url.pathname];
          return route.fulfill({ status, json });
        }
        if (url.origin === origin.origin && request.method() === 'GET' && !url.pathname.startsWith('/api/')) {
          return route.continue();
        }
        unexpected.push(`${request.method()} ${url.origin}${url.pathname}`);
        return route.abort();
      });
      const page = await context.newPage();
      page.on('pageerror', err => unexpected.push(err.message));
      await page.addInitScript(() => {
        window.authQaCsp = [];
        document.addEventListener('securitypolicyviolation', event => window.authQaCsp.push(event.violatedDirective));
      });

      for (const [lang, login, signup, story] of locales) {
        for (const [kind, route, other] of [['login', login, signup], ['register', signup, login]]) {
          await openPage(page, route);
          assert.equal(await page.locator('html').getAttribute('lang'), lang, route);
          assert.ok((await page.locator('.mv2-auth-story-title').textContent()).includes(story), route);
          assert.equal(await page.locator('.mv2-auth-story').isVisible(), device === 'desktop', route);
          assert.equal(await page.locator('main').count(), 1);
          assert.equal(await page.locator('input[type="password"]:visible').count(), 1);
          assert.equal(await page.locator('#google-btn').getAttribute('href'), '/api/auth/google/start?next=%2Fapp%2F');
          assert.equal((await page.locator('#link-registrati, #link-accedi').getAttribute('href')).split('?')[0], other);
          assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${route} ${device} overflows`);
          assert.deepEqual(await page.evaluate(() => window.authQaCsp), [], route);

          if (device === 'desktop' || device === 'mobile') await auditAccessibility(page);
          if (lang === 'it' && (device === 'desktop' || device === 'mobile')) {
            await page.screenshot({ path: path.join(out, `${kind}-${device}.png`), fullPage: true });
          }
        }
      }
      if (device === 'mobile') await checkFlows(page);
      await context.close();
    }
    assert.deepEqual(calls, ['/api/auth/login', '/api/auth/recover', '/api/auth/reset', '/api/auth/register']);
    assert.deepEqual(unexpected, []);
    console.log('Auth V2 passed: 40 localized page/viewport checks, axe audits and four simulated BFF requests.');
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
