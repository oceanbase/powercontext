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
(() => {
  const selector = '[data-memory-comparison]';
  const requests = new WeakMap();

  function reset(root, message = '') {
    requests.get(root)?.abort();
    requests.delete(root);
    root.querySelector('[data-candidates]').replaceChildren();
    root.querySelector('[data-comparison]').replaceChildren();
    root.querySelector('[data-feedback]').textContent = message;
    root.querySelector('[data-find]').hidden = false;
    root.querySelector('[data-hide]').hidden = true;
    root.querySelector('[data-retry-search]').hidden = true;
  }

  async function load(root, button) {
    const other = button.dataset.compare;
    const candidates = root.querySelector('[data-candidates]');
    const comparison = root.querySelector('[data-comparison]');
    const status = root.querySelector('[data-feedback]');
    if (!other) reset(root);
    requests.get(root)?.abort();
    const controller = new AbortController();
    requests.set(root, controller);
    const current = () => root.isConnected && requests.get(root) === controller;
    const {scope, artifact, revision, language} = root.dataset;
    const params = new URLSearchParams({scope, artifact, revision, lang: language});
    if (other) {
      params.set('other', other);
      params.set('other_revision', button.dataset.revision);
    }
    candidates.hidden = Boolean(other);
    root.querySelector('[data-find]').hidden = true;
    root.querySelector('[data-hide]').hidden = false;
    status.textContent = root.dataset.loading;
    let failure = other ? root.dataset.compareError : root.dataset.searchError;
    try {
      const response = await fetch('/dashboard/memory-comparison?' + params, {
        signal: controller.signal,
        cache: 'no-store',
        redirect: 'error'
      });
      if (!current()) return;
      if (response.status === 401 || response.status === 403) {
        clearAll(true);
        return;
      }
      if (response.status === 404) failure = root.dataset.unavailable;
      if (!response.ok) throw new Error();
      // 仅接收服务端模板中经过转义的对应片段。登录页和其他页面不能作为对比内容展示。
      const template = document.createElement('template');
      template.innerHTML = await response.text();
      if (!current()) return;
      const fragment = template.content.querySelector(other ? '[data-memory-diff]' : '[data-memory-suggestions]');
      if (!fragment || fragment.dataset.scope !== scope) throw new Error();
      status.textContent = '';
      if (other) {
        comparison.replaceChildren(fragment);
        fragment.querySelector('[data-close-diff]').onclick = () => {
          comparison.replaceChildren();
          candidates.hidden = false;
          button.focus();
        };
        fragment.focus();
      } else {
        candidates.replaceChildren(fragment);
        fragment.querySelector('[data-compare]')?.focus();
      }
    } catch {
      if (!current()) return;
      if (other) {
        candidates.hidden = false;
        button.focus();
      } else {
        root.querySelector('[data-retry-search]').hidden = false;
      }
      status.textContent = failure;
    } finally {
      if (current()) requests.delete(root);
    }
  }

  document.addEventListener('click', event => {
    const root = event.target.closest(selector);
    if (!root) return;
    if (event.target.closest('[data-hide]')) {
      reset(root);
      root.querySelector('[data-find]').focus();
    }
    const button = event.target.closest('[data-find], [data-retry-search], [data-compare]');
    if (button) void load(root, button);
  });

  function clearAll(denied = false, scope = null) {
    document.querySelectorAll(selector).forEach(root => {
      if (scope === null || root.dataset.scope === scope) reset(root, denied ? root.dataset.denied : '');
    });
  }

  document.addEventListener('dashboard:readDenied', event => {
    const {status, scope} = event.detail;
    clearAll(true, status === 401 ? null : scope);
  });
  // 历史恢复不触发 beforeRequest。即使后续请求失败，也不能保留原页面的内容。
  document.addEventListener('htmx:beforeHistorySave', () => clearAll());
  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    if ([401, 403].includes(event.detail.xhr?.status)) clearAll(true);
  });

  // 工作区和记忆列表都可能单独替换。在导航开始时就让旧请求失效。
  document.addEventListener('htmx:beforeRequest', event => {
    event.detail.target?.querySelectorAll(selector).forEach(root => reset(root));
  });
  document.addEventListener('htmx:afterRequest', event => {
    if ([401, 403].includes(event.detail.xhr?.status)) clearAll(true);
  });
  window.addEventListener('pagehide', () => clearAll());
})();
