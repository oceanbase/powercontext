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
  let pending;

  function clear(dialog) {
    pending?.abort();
    pending = null;
    dialog.querySelector('[data-memory-matches]').replaceChildren();
    dialog.querySelector('[data-memory-pair]').replaceChildren();
    dialog.querySelector('[data-memory-status]').textContent = '';
    const retry = dialog.querySelector('[data-memory-retry]');
    retry.hidden = true;
    retry.onclick = null;
  }

  function dismiss() {
    const dialog = document.getElementById('memory-comparison');
    if (!dialog?.open) return;
    clear(dialog);
    dialog.close();
  }

  function showMatches(dialog) {
    dialog.querySelector('[data-memory-pair]').replaceChildren();
    const matches = dialog.querySelector('[data-memory-matches]');
    matches.hidden = false;
    matches.querySelector('h3').focus();
  }

  async function load(dialog, candidate = null) {
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const matches = dialog.querySelector('[data-memory-matches]');
    const pair = dialog.querySelector('[data-memory-pair]');
    const status = dialog.querySelector('[data-memory-status]');
    const retry = dialog.querySelector('[data-memory-retry]');
    matches.hidden = Boolean(candidate);
    if (!candidate) matches.replaceChildren();
    pair.replaceChildren();
    retry.hidden = true;
    retry.onclick = null;
    dialog.scrollTop = 0;
    status.textContent = dialog.dataset.loading;

    try {
      const response = await fetch(dialog.dataset.url, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', referrerPolicy: 'origin',
        headers: {'Content-Type': 'application/json'}, signal: controller.signal,
        body: JSON.stringify({
          scope: dialog.dataset.scope, source: JSON.parse(dialog.dataset.source), candidate,
        }),
      });
      const html = response.ok ? await response.text() : '';
      if (pending !== controller || !dialog.isConnected || !dialog.open) return;
      if ([401, 403, 404, 410].includes(response.status)) {
        clear(dialog);
        status.textContent = response.status === 401 || response.status === 403
          ? dialog.dataset.denied : dialog.dataset.unavailable;
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      const template = document.createElement('template');
      template.innerHTML = html;
      const result = template.content.querySelector(candidate ? '[data-memory-diff]' : '[data-memory-suggestions]');
      if (!result) throw new Error('unavailable');
      status.textContent = '';
      (candidate ? pair : matches).replaceChildren(result);
      result.querySelector('h3').focus();
    } catch {
      if (pending !== controller || !dialog.isConnected || !dialog.open) return;
      status.textContent = candidate ? dialog.dataset.compareError : dialog.dataset.searchError;
      retry.onclick = () => load(dialog, candidate);
      retry.hidden = false;
      retry.focus();
    }
  }

  document.addEventListener('click', event => {
    const dialog = document.getElementById('memory-comparison');
    if (!dialog) return;
    if (event.target.closest('[data-memory-search]')) {
      dialog.showModal();
      void load(dialog);
    } else if (event.target.closest('[data-memory-close]')) {
      dismiss();
    } else if (event.target.closest('[data-memory-back]')) {
      showMatches(dialog);
    } else if (event.target.closest('#memory-comparison a[href]')) {
      dialog.close();
    } else {
      const button = event.target.closest('[data-memory-compare]');
      if (button) void load(dialog, JSON.parse(button.dataset.memoryCompare));
    }
  });

  document.addEventListener('close', event => {
    if (event.target.id === 'memory-comparison' && !event.target.open) clear(event.target);
  }, true);
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target?.querySelector('#memory-comparison')) dismiss();
  });
  document.addEventListener('change', event => {
    if (event.target.id === 'scope') dismiss();
  });
  document.addEventListener('htmx:beforeHistorySave', dismiss);
  window.addEventListener('popstate', dismiss);
  window.addEventListener('pagehide', dismiss);
})();
