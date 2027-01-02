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
  const transfers = new WeakMap();

  // The Server checks the authorized manifest and archive before releasing bytes.
  // Also bind the response to the manifest visible when this download began.
  async function matches(form, bytes) {
    if (bytes.byteLength !== Number(form.dataset.size)) return false;
    if (!window.crypto?.subtle) return true;
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    const hex = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
    return hex === form.dataset.digest;
  }

  function clear(root, reason) {
    transfers.get(root)?.abort();
    root.querySelector('[data-package-manifest]')?.remove();
    const status = root.querySelector('[data-package-feedback]');
    if (status) {
      status.textContent = reason ? root.dataset[reason] : '';
      root.querySelector('[data-package-reload]').hidden = !reason;
    }
  }

  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches('[data-package-download]')) return;
    event.preventDefault();
    const button = form.querySelector('button');
    if (button.disabled) return;
    button.disabled = true;
    const root = form.closest('#skill-package');
    const feedback = root.querySelector('[data-package-feedback]');
    feedback.textContent = root.dataset.downloading;
    const controller = new AbortController();
    transfers.set(root, controller);
    const timeout = setTimeout(() => controller.abort(), 60000);
    try {
      const response = await fetch(form.action, {
        method: 'POST', body: new FormData(form), credentials: 'same-origin',
        cache: 'no-store', redirect: 'error', signal: controller.signal,
      });
      if (!form.isConnected) return;
      if (!response.ok || response.headers.get('Content-Type') !== 'application/zip') {
        const failure = {401: 'denied', 403: 'denied', 404: 'missing', 410: 'missing', 502: 'invalid'};
        clear(root, failure[response.status] || 'failed');
        return;
      }
      const bytes = await response.arrayBuffer();
      const valid = await matches(form, bytes);
      if (!form.isConnected) return;
      if (!valid) {
        clear(root, 'invalid');
        return;
      }
      const a = document.createElement('a');
      a.href = URL.createObjectURL(new Blob([bytes], {type: 'application/zip'}));
      a.download = `skill-r${form.elements.namedItem('revision').value}.zip`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
      feedback.textContent = '';
    } catch {
      if (form.isConnected) clear(root, 'failed');
    } finally {
      transfers.delete(root);
      clearTimeout(timeout);
      button.disabled = false;
    }
  });

  // The workspace serializes its navigations. Drop the old form immediately,
  // including while a slow Scope switch or history request is still in flight.
  document.addEventListener('htmx:beforeRequest', event => {
    const root = document.getElementById('skill-package');
    if (!root || !event.detail.target?.contains(root)) return;
    clear(root);
    const {xhr} = event.detail;
    const recover = done => {
      if (done.detail.xhr !== xhr) return;
      document.removeEventListener('htmx:afterRequest', recover);
      document.removeEventListener('htmx:sendAbort', recover);
      if (root.isConnected) clear(root, 'failed');
    };
    document.addEventListener('htmx:afterRequest', recover);
    document.addEventListener('htmx:sendAbort', recover);
  });
  // Clear stale package metadata if any Dashboard request (HTMX or native fetch in Scope picker)
  // reports an expired session (401). Keep readable Skill details when an unrelated source read returns 403.
  document.addEventListener('htmx:afterRequest', event => {
    if (event.detail.xhr?.status !== 401) return;
    const root = document.getElementById('skill-package');
    if (root) clear(root, 'denied');
  });
  document.addEventListener('powercontext:access-lost', event => {
    if (event.detail?.status !== 401) return;
    const root = document.getElementById('skill-package');
    if (root) clear(root, 'denied');
  });
  // With historyCacheSize: 0, Back/Forward restores via htmx:historyCacheMiss without htmx:beforeRequest.
  // Abort any in-flight transfer immediately and offer reload recovery if history restoration fails.
  document.addEventListener('htmx:historyCacheMiss', () => {
    const root = document.getElementById('skill-package');
    if (root) clear(root);
  });
  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const root = document.getElementById('skill-package');
    if (!root || !root.isConnected) return;
    const status = event.detail.xhr?.status;
    const reloadLink = root.querySelector('[data-package-reload] a');
    if (reloadLink) {
      reloadLink.href = location.href;
      reloadLink.setAttribute('hx-boost', 'false');
    }
    clear(root, [401, 403].includes(status) ? 'denied' : 'failed');
  });
  window.addEventListener('pagehide', () => {
    const root = document.getElementById('skill-package');
    if (root) clear(root);
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && document.getElementById('skill-package')) location.reload();
  });
})();
