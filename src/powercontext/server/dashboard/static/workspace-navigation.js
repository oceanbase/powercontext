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
  const currentPath = () => location.pathname + location.search + location.hash;
  let lastCommitted = currentPath();
  const active = xhr => xhr && xhr.readyState !== XMLHttpRequest.DONE;

  function remember(path) {
    if (path) lastCommitted = path;
  }

  function restoreCommittedUrl() {
    if (!lastCommitted) return;
    const committed = new URL(lastCommitted, location.href);
    const target = committed.pathname + committed.search + committed.hash;
    if (currentPath() !== target) {
      history.replaceState(history.state, document.title, target);
    }
  }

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

  function failRestore(xhr) {
    if (!activeRestore || activeRestore.xhr !== xhr) return;
    activeRestore = null;
    restoreCommittedUrl();
  }

  document.addEventListener('htmx:pushedIntoHistory', event => remember(event.detail.path));
  document.addEventListener('htmx:replacedInHistory', event => remember(event.detail.path));

  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target?.id !== 'workspace') return;
    if (activeRestore) {
      abortRestore();
      restoreCommittedUrl();
    }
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
    restore.xhr.addEventListener('error', () => failRestore(restore.xhr), {once: true});
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    failRestore(event.detail.xhr);
  });

  document.addEventListener('htmx:historyRestore', event => {
    remember(event.detail.path);
    abortWorkspace();
    const restore = activeRestore;
    if (!restore) return;
    activeRestore = null;
    if (restore.path !== event.detail.path && active(restore.xhr)) restore.xhr.abort();
  });

  document.addEventListener('htmx:load', event => {
    if (event.target?.id === 'workspace') remember(currentPath());
  });
})();
