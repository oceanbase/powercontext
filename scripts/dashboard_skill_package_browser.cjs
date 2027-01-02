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

// 指向专用测试空间中已发布的两个版本。浏览器只使用登录表单建立的会话。
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const {readFile} = require('node:fs/promises');
const {join} = require('node:path');
const {chromium} = require('playwright');

async function main() {
  const [base, scope, artifact, other] = process.argv.slice(2);
  assert(base && scope && artifact && other && scope !== other && process.env.POWERCONTEXT_TOKEN);
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
    page.setDefaultTimeout(10000);
    const errors = [];
    const downloads = [];
    const requests = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('download', download => downloads.push(download));
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname === '/dashboard/skill-package') requests.push(url.searchParams);
    });
    const snapshot = async name => {
      if (process.env.DASHBOARD_EVIDENCE) {
        await page.evaluate(() => window.scrollTo(0, 0));
        await page.screenshot({path: join(process.env.DASHBOARD_EVIDENCE, '3612-' + name + '.png'), animations: 'disabled'});
      }
    };
    const location = (revision, lang = 'en') => base + '/dashboard/skill?' +
      new URLSearchParams({scope, artifact, revision, lang});
    const root = page.locator('[data-skill-package]');
    const manifest = root.locator('[data-manifest]');
    const download = root.locator('[data-download]');
    const feedback = root.locator('[data-status]');
    const retry = root.locator('[data-retry]');
    const endpoint = '**/dashboard/skill-package?*';
    // 先让服务端生成响应，等导航结束再交给浏览器。
    const deferResponse = async pattern => {
      let release, received;
      const status = new Promise(resolve => { received = resolve; });
      const held = new Promise(resolve => { release = resolve; });
      await page.route(pattern, async route => {
        const response = await route.fetch();
        received(response.status());
        await held;
        await route.fulfill({response}).catch(() => {});
      }, {times: 1});
      return {request: page.waitForRequest(pattern), status, release};
    };
    const revision = async number => {
      await page.locator('#revision-history summary').first().click();
      await page.locator('#revision-history a[href*="revision=' + number + '"][href$="#skill-files"]').first().click();
      await page.waitForURL(url => url.searchParams.get('revision') === String(number));
    };

    await page.goto(location(2));
    await page.locator('[name="token"]').fill(process.env.POWERCONTEXT_TOKEN);
    await page.locator('button[type="submit"]').click();
    await page.waitForURL(url => !url.pathname.endsWith('/session'));
    await page.goto(location(2));
    await manifest.waitFor();
    assert.match(await manifest.innerText(), /scripts\/check.sh/);
    assert.match(await manifest.innerText(), /references\/版本\/检查清单.md/);
    assert(!(await page.content()).includes(process.env.POWERCONTEXT_TOKEN));
    await snapshot('revision2');
    await revision(1);
    await manifest.waitFor();
    assert.doesNotMatch(await manifest.innerText(), /scripts\/check.sh/);
    // 下载和后退的响应都晚于前进时，旧请求不能替换地址栏所指的版本或继续保存。
    const zip = await deferResponse(endpoint);
    await download.click();
    const transfer = await zip.request;
    assert.equal(new URL(transfer.url()).searchParams.get('download'), '1');
    const back = await deferResponse('**/dashboard/skill?*');
    await page.goBack();
    const previous = await back.request;
    assert.equal(previous.headers()['hx-history-restore-request'], 'true');
    assert.equal(new URL(previous.url()).searchParams.get('revision'), '2');
    assert.equal(await manifest.count(), 0);
    await page.goForward();
    await manifest.waitFor();
    back.release();
    zip.release();
    assert(!(await previous.response()), 'Superseded history request was not cancelled');
    assert(!(await transfer.response()), 'Superseded ZIP request was not cancelled');
    assert.equal(new URL(page.url()).searchParams.get('revision'), '1');
    assert.doesNotMatch(await manifest.innerText(), /scripts\/check.sh/);
    assert.equal(downloads.length, 0);

    // 从没有文件面板的列表连续后退。迟到的 r2 不得覆盖 r1 或让用户下载 r2。
    await revision(2);
    await manifest.waitFor();
    assert.match(await manifest.innerText(), /scripts\/check.sh/);
    await page.locator('.skill-reading a.back-link').click();
    await page.waitForURL(url => url.pathname === '/dashboard/methods' && url.searchParams.get('kind') === 'skill');
    await root.waitFor({state: 'detached'});
    const fromList = await deferResponse('**/dashboard/skill?*');
    await page.goBack();
    const firstRestore = await fromList.request;
    assert.equal(await fromList.status, 200);
    assert.equal(firstRestore.headers()['hx-history-restore-request'], 'true');
    assert.equal(new URL(firstRestore.url()).searchParams.get('revision'), '2');
    assert.equal(await root.count(), 0);
    await page.goBack();
    await manifest.waitFor();
    fromList.release();
    assert(!(await firstRestore.response()), 'List restore replaced the selected revision');
    assert.equal(new URL(page.url()).searchParams.get('revision'), '1');
    assert.doesNotMatch(await manifest.innerText(), /scripts\/check.sh/);

    const [file] = await Promise.all([page.waitForEvent('download'), download.click()]);
    const bytes = await readFile(await file.path());
    assert.equal(file.suggestedFilename(), 'skill-r1.zip');
    assert.equal(bytes.length, Number(await manifest.getAttribute('data-size')));
    assert.equal(createHash('sha256').update(bytes).digest('hex'), await manifest.getAttribute('data-digest'));
    assert(bytes.includes(Buffer.from('references/版本/检查清单.md')));
    assert(!bytes.includes(Buffer.from('scripts/check.sh')));
    assert(requests.every(params => params.get('scope') === scope && params.get('artifact') === artifact));
    assert.equal(requests.at(-1).get('revision'), '1');
    assert.equal(requests.at(-1).get('download'), '1');
    await snapshot('revision1');

    // 历史恢复走独立的 XHR。失败时只能重新载入地址栏对应的版本。
    const restore = async status => {
      const response = page.waitForResponse(item =>
        item.request().headers()['hx-history-restore-request'] === 'true');
      await page.goBack();
      assert.equal((await response).status(), status);
      await retry.waitFor();
      assert.equal(new URL(page.url()).searchParams.get('revision'), '2');
      assert.equal(await manifest.count(), 0);
      assert.equal(await download.count(), 0);
    };
    await page.route('**/dashboard/skill?*', route => route.fulfill({status: 503}), {times: 1});
    await restore(503);
    assert.match(await feedback.innerText(), /Transfer failed/);
    await retry.click();
    await manifest.waitFor();
    assert.match(await manifest.innerText(), /scripts\/check.sh/);
    await revision(1);
    await manifest.waitFor();

    // 修改浏览器实际收到的字节, 保持长度不变。
    await page.route(endpoint, async route => {
      const response = await route.fetch();
      const body = await response.body();
      body[0] ^= 1;
      await route.fulfill({response, body});
    }, {times: 1});
    await download.click();
    await retry.waitFor();
    assert.match(await feedback.innerText(), /Download blocked/);
    assert.equal(await manifest.count(), 0);
    await snapshot('blocked');
    for (const [status, message] of [[503, /Transfer failed/], [404, /unavailable/], [403, /Access denied/]]) {
      await page.route(endpoint, route => route.fulfill({status}), {times: 1});
      await retry.click();
      await retry.waitFor();
      assert.match(await feedback.innerText(), message);
    }
    await retry.click();
    await manifest.waitFor();

    // 保留上一个版本的清单请求, 等待导航后才交付。
    const lateManifest = await deferResponse(endpoint);
    await revision(2);
    const stale = await lateManifest.request;
    await revision(1);
    await manifest.waitFor();
    lateManifest.release();
    assert(!(await stale.response()), 'Superseded manifest request was not cancelled');
    assert.doesNotMatch(await manifest.innerText(), /scripts\/check.sh/);
    await page.goto(location(2, 'zh'));
    await manifest.waitFor();
    await snapshot('zh');
    await page.locator('.scope-picker .ts-control').click();
    await page.locator('.scope-picker [data-value="' + other + '"]').first().click();
    await page.waitForURL(url => url.searchParams.get('scope') === other);
    assert.equal(await root.count(), 0);
    await page.goto(location(1));
    await manifest.waitFor();
    await page.context().clearCookies();
    await download.click();
    await retry.waitFor();
    assert.match(await feedback.innerText(), /Access denied/);
    assert.equal(await manifest.count(), 0);
    await page.goto(location(2));
    await page.locator('[name="token"]').fill(process.env.POWERCONTEXT_TOKEN);
    await page.locator('button[type="submit"]').click();
    await page.waitForURL(url => !url.pathname.endsWith('/session'));
    await page.goto(location(2));
    await manifest.waitFor();
    await revision(1);
    await manifest.waitFor();
    await page.context().clearCookies();
    await restore(401);
    assert.match(await feedback.innerText(), /Access denied/);
    await retry.click();
    await page.locator('[name="token"]').waitFor();
    assert.equal(downloads.length, 1);
    assert.deepEqual(errors, []);
    console.log('Passed: two revisions, verified old ZIP, rejected corruption, retries, rapid Back/Forward, double Back from list, cancelled reads, Scope and session change');
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
