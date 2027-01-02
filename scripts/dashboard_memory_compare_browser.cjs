/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// 使用独立测试范围和登录表单建立的会话。测试数据及启动步骤见 Dashboard 开发文档。
const assert = require('node:assert/strict');
const {join} = require('node:path');
const {chromium} = require('playwright');

async function main() {
  const [base, scope, artifact, candidate, identical, other, outside] = process.argv.slice(2);
  assert(base && scope && artifact && candidate && identical && other && outside && process.env.POWERCONTEXT_TOKEN);
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
    page.setDefaultTimeout(10000);
    const errors = [];
    const calls = [];
    const endpoint = '**/dashboard/memory-comparison?*';
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname === '/dashboard/memory-comparison') calls.push(url.searchParams);
    });
    const detail = lang => base + '/dashboard/notes?' + new URLSearchParams({scope, artifact, revision: 1, lang});
    const root = page.locator('[data-memory-comparison]:visible');
    const find = root.locator('[data-find]');
    const matches = root.locator('[data-memory-suggestions]');
    const compare = id => root.locator('[data-compare="' + id + '"]');
    const diff = root.locator('[data-memory-diff]');
    const close = diff.locator('[data-close-diff]');
    const feedback = root.locator('[data-feedback]');
    const snapshot = async name => {
      if (!process.env.DASHBOARD_EVIDENCE) return;
      await page.locator('.note-detail-grid:visible').evaluate(el => el.scrollIntoView({block: 'start', behavior: 'instant'}));
      await page.screenshot({path: join(process.env.DASHBOARD_EVIDENCE, '1942-' + name + '.png'), animations: 'disabled'});
    };
    await page.goto(detail('en'));
    await page.locator('[name="token"]').fill(process.env.POWERCONTEXT_TOKEN);
    await page.locator('button[type="submit"]').click();
    await page.goto(detail('en'));
    await find.waitFor();
    assert.equal(calls.length, 0);
    assert(!(await page.content()).includes(process.env.POWERCONTEXT_TOKEN));
    await page.route(endpoint, route => route.fulfill({status: 503}), {times: 1});
    await find.click();
    await root.locator('[data-retry-search]').click();
    await matches.waitFor();
    assert.equal(calls.length, 2);
    assert.equal(await matches.locator('a').count(), 2);
    for (const link of await matches.locator('a').all()) {
      const url = new URL(await link.getAttribute('href'), base);
      assert.equal(url.pathname, '/dashboard/notes');
      assert.equal(url.searchParams.get('scope'), scope);
      assert.equal(url.searchParams.get('revision'), '1');
      assert([candidate, identical].includes(url.searchParams.get('artifact')));
    }
    assert(!(await matches.innerText()).includes(outside));
    await snapshot('suggestions');
    await compare(candidate).click();
    await diff.waitFor();
    assert.equal(await diff.locator('del').textContent(), '11');
    assert.equal(await diff.locator('ins').textContent(), '12');
    assert.equal(calls.at(-1).get('other_revision'), '1');
    assert.deepEqual(await diff.locator('.note-text').allTextContents(), ['11', '12'].map(version =>
      'Release environment requires Python 3.' + version + '.\n部署区域：杭州。'));
    await snapshot('compare');

    const processing = '**/dashboard/artifact-processing-status?*';
    const refresh = page.locator('[data-processing-refresh]');
    const denied = async () => {
      await feedback.getByText(/Access was lost/).waitFor();
      assert.equal(await matches.count(), 0);
      assert.equal(await diff.count(), 0);
    };
    const holdComparison = async () => {
      let release;
      const held = new Promise(resolve => { release = resolve; });
      let received;
      const ready = new Promise(resolve => { received = resolve; });
      await page.route(endpoint, async route => {
        const response = await route.fetch();
        received();
        await held;
        await route.fulfill({response}).catch(() => {});
      }, {times: 1});
      await compare(candidate).click();
      await ready;
      return release;
    };
    // 仅搜索范围，不选择选项，也不触发 HTMX 导航。
    const cookies = await page.context().cookies();
    const searchScope = async (status, query = 'picker-' + status) => {
      if (status === 401) await page.context().clearCookies();
      else await page.route('**/dashboard/scope-options?query=' + query + '&*',
        route => route.fulfill({status}), {times: 1});
      await page.locator('.scope-picker .ts-control').click();
      const input = page.locator('.scope-picker .dropdown-input');
      const response = page.waitForResponse(item => new URL(item.url()).searchParams.get('query') === query);
      await input.fill(query);
      assert.equal((await response).status(), status);
      await page.locator('.scope-picker .ts-wrapper.loading').waitFor({state: 'hidden'});
      await page.locator('[data-scope-error]').waitFor();
      await input.press('Escape');
      assert.equal(new URL(page.url()).searchParams.get('scope'), scope);
    };
    for (const status of [503, 403]) {
      await searchScope(status);
      assert(await diff.isVisible());
      assert.equal(await matches.count(), 1);
    }
    await searchScope(401);
    await denied();
    await page.context().addCookies(cookies);
    await find.click();
    // 401 到达时尚未返回的对比请求也必须失效。
    const resume = await holdComparison();
    const aborted = page.waitForEvent('requestfailed',
      request => new URL(request.url()).pathname === '/dashboard/memory-comparison');
    await searchScope(401, 'pending-comparison');
    await denied();
    resume();
    await aborted;
    await denied();
    await page.context().addCookies(cookies);
    await page.goto(detail('en'));
    // 先等选择器预载完毕，再让处理面板独立遇到会话失效。
    await page.waitForFunction(id => Boolean(document.querySelector('#scope')?.tomselect?.options[id]), other);
    await find.click();
    await compare(candidate).click();
    await diff.waitFor();

    // 临时服务错误不等同于撤权。处理面板确认拒绝后必须同时清理两个视图。
    for (const status of [503, 403]) {
      await page.route(processing, route => route.fulfill({status}), {times: 1});
      await refresh.click();
      await page.waitForFunction(() => !document.querySelector('[data-processing-refresh]').disabled);
      if (status === 503) assert(await diff.isVisible());
      else await denied();
    }
    await find.click();
    await compare(candidate).click();
    await diff.waitFor();
    await page.context().clearCookies();
    await refresh.click();
    await denied();
    await page.context().addCookies(cookies);
    await find.click();
    await compare(candidate).click();
    await diff.waitFor();
    await close.click();
    assert(await compare(candidate).evaluate(button => button === document.activeElement));
    await compare(identical).click();
    await diff.waitFor();
    assert.match(await diff.innerText(), /Identical text/);
    assert.equal(await diff.locator('del, ins').count(), 0);
    await snapshot('identical');
    await close.click();
    const identity = page.locator('#note-reading details.supporting-details').last();
    await identity.locator('summary').click();
    assert(await identity.evaluate(element => element.open));
    await identity.locator('summary').click();
    await page.route(endpoint, route => route.fulfill({status: 404}), {times: 1});
    await compare(candidate).click();
    await feedback.getByText(/unavailable/).waitFor();
    assert.equal(await diff.count(), 0);

    // 切换成功后再交付旧范围的响应。
    const release = await holdComparison();
    await page.locator('.scope-picker .ts-control').click();
    await page.locator('.scope-picker [data-value="' + other + '"]').first().click();
    await page.waitForURL(url => url.searchParams.get('scope') === other);
    release();
    await page.locator('[data-memory-comparison][data-scope="' + other + '"]:visible').waitFor();
    await find.click();
    await matches.waitFor();
    assert.match(await matches.innerText(), /No similar memories/);
    assert.equal(await diff.count(), 0);
    assert(!(await root.innerText()).includes(candidate));

    // 从另一个工作区返回，等会话失效后再后退。恢复失败时不得保留旧工作区的对比。
    await page.locator('.scope-picker .ts-control').click();
    await page.locator('.scope-picker [data-value="' + scope + '"]').first().click();
    await page.waitForURL(url => url.searchParams.get('scope') === scope);
    await page.locator('[data-memory-comparison][data-scope="' + scope + '"]:visible').waitFor();
    await find.click();
    await root.locator('[data-compare]').first().click();
    await diff.waitFor();
    await page.context().clearCookies();
    const restored = page.waitForResponse(item => item.request().headers()['hx-history-restore-request'] === 'true');
    await page.goBack();
    assert.equal((await restored).status(), 401);
    assert.equal(new URL(page.url()).searchParams.get('scope'), other);
    assert.equal(await matches.count(), 0);
    assert.equal(await diff.count(), 0);
    await page.context().addCookies(cookies);

    await page.goto(detail('zh'));
    await find.click();
    await compare(candidate).click();
    await diff.waitFor();
    await snapshot('zh');
    await close.click();
    await page.setViewportSize({width: 390, height: 844});
    await page.goto(detail('zh'));
    await find.click();
    await compare(candidate).click();
    await diff.waitFor();
    assert(await diff.evaluate(node => node.scrollWidth <= node.clientWidth));
    await snapshot('mobile');
    await close.click();
    await page.context().clearCookies();
    await compare(candidate).click();
    await feedback.getByText(/访问权限/).waitFor();
    assert.equal(await matches.count(), 0);
    assert.equal(await diff.count(), 0);
    assert.deepEqual(errors, []);
    console.log('Passed: search, retry, exact links, changes, identical text, missing revision, Scope picker denial and cancellation, Scope switch and sign-out');
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
