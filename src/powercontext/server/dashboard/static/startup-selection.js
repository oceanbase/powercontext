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
  // Both layouts carry the current tags and a conditional write form.
  function clearSelection() {
    for (const panel of document.querySelectorAll('[data-startup-selection]')) {
      panel.dataset.startupStatus = 'denied';
      panel.setAttribute('role', 'alert');
      panel.textContent = panel.dataset.denied;
    }
  }

  // A note read started before a background 401 must not restore those forms.
  function trackRead({detail}) {
    const {xhr, path, pathInfo} = detail;
    const url = path || pathInfo?.finalRequestPath || pathInfo?.requestPath;
    if (!xhr || !url || new URL(url, location.href).pathname !== '/dashboard/notes') return;
    const cancel = () => xhr.abort();
    document.addEventListener('powercontext:access-denied', cancel, {once: true});
    xhr.addEventListener('loadend', () => {
      document.removeEventListener('powercontext:access-denied', cancel);
    }, {once: true});
  }

  function onError({detail}) {
    if ([401, 403].includes(detail.xhr?.status)) clearSelection();
  }

  // HTMX may deliver a full Dashboard login page for an expired session before
  // responseError fires. Clear startup controls, then preserve the workspace
  // listener's existing login-page swap and error handling.
  function beforeSwap({detail}) {
    const xhr = detail.xhr;
    if (![401, 403].includes(xhr?.status)) return;
    const dashboardHtml = xhr.getResponseHeader?.('X-Dashboard-HTML') === '1';
    if (!dashboardHtml) return;
    clearSelection();
  }

  document.addEventListener('powercontext:access-denied', clearSelection);
  document.addEventListener('htmx:beforeSwap', beforeSwap);
  document.addEventListener('htmx:beforeRequest', trackRead);
  document.addEventListener('htmx:historyCacheMiss', trackRead);
  document.addEventListener('htmx:historyCacheMissLoadError', onError);
  document.addEventListener('htmx:responseError', onError);
})();
