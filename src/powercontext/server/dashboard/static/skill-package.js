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
  let activeDownload = null;

  function cancelDownload() {
    activeDownload?.abort();
    activeDownload = null;
  }

  function cancelPending() {
    const previous = pending;
    pending = null;
    previous?.abort();
    cancelDownload();
  }

  function packagePanel(link) {
    return link.closest('[data-skill-package]') || document.querySelector('[data-skill-package]');
  }

  function showPackageMessage(panel, message) {
    if (panel) panel.textContent = message;
  }

  function denyPackage(panel) {
    if (!panel) return;
    panel.textContent = panel.dataset.denied || 'Access denied.';
    panel.dataset.packageStatus = 'denied';
    delete panel.dataset.scope;
    delete panel.dataset.artifact;
    delete panel.dataset.revision;
    for (const link of document.querySelectorAll('#revision-history a[href$="#skill-package"]')) {
      link.remove();
    }
  }

  function trackRead(xhr) {
    pending = xhr;
    xhr.addEventListener('loadend', () => {
      if (pending === xhr) pending = null;
    }, {once: true});
  }

  document.addEventListener('powercontext:access-denied', () => {
    cancelPending();
    denyPackage(document.querySelector('[data-skill-package]'));
  });

  function suggestedFilename(response, panel) {
    const disposition = response.headers.get('Content-Disposition') || '';
    const match = disposition.match(/filename="?([^";]+)"?/i);
    return match?.[1] || `skill-r${panel?.dataset.revision || 'download'}.zip`;
  }

  document.addEventListener('click', event => {
    const target = event.target;
    const link = target && typeof target.closest === 'function'
      ? target.closest('[data-skill-package-download]')
      : null;
    if (!link) return;
    event.preventDefault();
    cancelDownload();
    const panel = packagePanel(link);
    const controller = new AbortController();
    activeDownload = controller;
    fetch(link.href, {credentials: 'same-origin', signal: controller.signal})
      .then(async response => {
        if (activeDownload !== controller) return;
        if (response.status === 401 || response.status === 403) {
          cancelPending();
          denyPackage(panel);
          return;
        }
        if (!response.ok) {
          showPackageMessage(panel, panel?.dataset.error || 'Could not download the package.');
          return;
        }
        const archive = await response.blob();
        if (activeDownload !== controller) return;
        const objectURL = URL.createObjectURL(archive);
        const download = document.createElement('a');
        download.href = objectURL;
        download.download = suggestedFilename(response, panel);
        document.body.appendChild(download);
        download.click();
        download.remove();
        setTimeout(() => URL.revokeObjectURL(objectURL), 0);
      })
      .catch(error => {
        if (error?.name !== 'AbortError' && activeDownload === controller) {
          showPackageMessage(panel, panel?.dataset.error || 'Could not download the package.');
        }
      })
      .finally(() => {
        if (activeDownload === controller) activeDownload = null;
      });
  });

  document.addEventListener('htmx:historyCacheMiss', event => {
    const {path, xhr} = event.detail;
    cancelPending();
    const panel = document.querySelector('[data-skill-package]');
    if (!panel && new URL(path, location.href).pathname !== '/dashboard/skill') return;
    // Keep no files or active download from the old revision during restoration.
    if (panel) panel.textContent = '';
    trackRead(xhr);
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const {xhr} = event.detail;
    if (pending !== xhr) return;
    const panel = document.querySelector('[data-skill-package]');
    if (!panel) return;
    if (xhr.status === 401 || xhr.status === 403) denyPackage(panel);
    else panel.textContent = panel.dataset.error;
  });

  document.addEventListener('htmx:beforeRequest', event => {
    const {target, xhr, pathInfo} = event.detail;
    if (target?.id !== 'workspace') return;
    cancelPending();
    // A revision response can replace the whole workspace after a picker 401.
    const path = pathInfo?.finalRequestPath || pathInfo?.requestPath;
    if (path && new URL(path, location.href).pathname === '/dashboard/skill') trackRead(xhr);
  });
})();
