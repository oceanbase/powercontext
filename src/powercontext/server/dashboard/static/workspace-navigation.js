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
  let activeWorkspace = null;
  let activeRestore = null;
  const active = xhr => xhr && xhr.readyState !== XMLHttpRequest.DONE;

  function abortRestore() {
    const pending = activeRestore;
    activeRestore = null;
    if (active(pending?.xhr)) pending.xhr.abort();
  }

  function abortWorkspace() {
    const pending = activeWorkspace;
    activeWorkspace = null;
    if (active(pending)) pending.abort();
  }

  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target?.id !== 'workspace') return;
    abortRestore();
    activeWorkspace = event.detail.xhr;
  });

  document.addEventListener('htmx:afterRequest', event => {
    if (activeWorkspace === event.detail.xhr) activeWorkspace = null;
  });

  document.addEventListener('htmx:historyCacheMiss', event => {
    abortRestore();
    abortWorkspace();
    const restore = {xhr: event.detail.xhr, path: event.detail.path};
    activeRestore = restore;
    restore.xhr.addEventListener('loadend', () => {
      if (activeRestore === restore) activeRestore = null;
    }, {once: true});
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    if (activeRestore?.xhr === event.detail.xhr) activeRestore = null;
  });

  document.addEventListener('htmx:historyRestore', event => {
    const restore = activeRestore;
    if (!restore) return;
    activeRestore = null;
    if (restore.path !== event.detail.path && active(restore.xhr)) restore.xhr.abort();
  });
})();
