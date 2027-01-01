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
  // HTMX history restores use their own XHR outside the workspace's hx-sync.
  let pending = null;

  function cancelRestore() {
    const previous = pending;
    pending = null;
    previous?.abort();
  }

  document.addEventListener('htmx:historyCacheMiss', event => {
    const {path, xhr} = event.detail;
    cancelRestore();
    const panel = document.querySelector('[data-skill-package]');
    if (!panel && new URL(path, location.href).pathname !== '/dashboard/skill') return;
    // Keep no files or active download from the old revision during restoration.
    if (panel) panel.textContent = '';
    pending = xhr;
    xhr.addEventListener('loadend', () => {
      if (pending === xhr) pending = null;
    }, {once: true});
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const {xhr} = event.detail;
    if (pending !== xhr) return;
    const panel = document.querySelector('[data-skill-package]');
    if (!panel) return;
    const denied = xhr.status === 401 || xhr.status === 403;
    panel.textContent = denied ? panel.dataset.denied : panel.dataset.error;
  });

  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target?.id === 'workspace') cancelRestore();
  });
})();
