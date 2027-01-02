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
  const instances = new Map();
  const pendingNotes = new Set();

  function clearComparison(root, state) {
    state.compareSeq += 1;
    state.compareController?.abort();
    root.querySelector('[data-similar-compare]').hidden = true;
    root.querySelector('[data-similar-compare-status]').textContent = '';
    root.querySelector('[data-similar-compare-meta]').textContent = '';
    root.querySelector('[data-similar-diff-body]').replaceChildren();
  }

  function clearAll(root, state) {
    state.searchSeq += 1;
    state.searchController?.abort();
    root.querySelector('[data-similar-find]').disabled = false;
    root.querySelector('[data-similar-feedback]').textContent = '';
    root.querySelector('[data-similar-truncated]').hidden = true;
    root.querySelector('[data-similar-retry]').hidden = true;
    root.querySelector('[data-similar-list]').replaceChildren();
    clearComparison(root, state);
  }

  function clearDenied() {
    for (const xhr of pendingNotes) {
      if (xhr.readyState !== XMLHttpRequest.DONE) xhr.abort();
    }
    for (const [root, state] of instances) {
      clearAll(root, state);
      root.querySelector('[data-similar-feedback]').textContent = root.dataset.denied;
    }
  }

  function appendCell(row, text, preserveWhitespace = false) {
    const cell = document.createElement('td');
    cell.textContent = text;
    if (preserveWhitespace) cell.style.whiteSpace = 'pre-wrap';
    row.appendChild(cell);
  }

  async function runCompare(root, state, targetArtifact, targetRevision) {
    state.compareController?.abort();
    const controller = new AbortController();
    state.compareController = controller;
    const seq = ++state.compareSeq;
    const box = root.querySelector('[data-similar-compare]');
    const status = root.querySelector('[data-similar-compare-status]');
    const meta = root.querySelector('[data-similar-compare-meta]');
    const body = root.querySelector('[data-similar-diff-body]');
    box.hidden = false;
    status.textContent = root.dataset.loading;
    meta.textContent = '';
    body.replaceChildren();

    const params = new URLSearchParams({
      scope: root.dataset.scope,
      left_artifact: root.dataset.artifact,
      left_revision: root.dataset.revision,
      right_artifact: targetArtifact,
      right_revision: String(targetRevision),
    });
    try {
      const response = await fetch(`/dashboard/notes/compare?${params.toString()}`, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.compareSeq !== seq) return;
      if (response.status === 401 || response.status === 403) {
        clearDenied();
        return;
      }
      if (response.status === 404) {
        status.textContent = root.dataset.unavailable;
        return;
      }
      if (!response.ok) {
        status.textContent = root.dataset.error;
        return;
      }
      const data = await response.json();
      if (!root.isConnected || state.compareSeq !== seq) return;
      meta.textContent =
        `${data.left.artifact_id} @ r${data.left.revision} (${data.left.kind})  vs  ` +
        `${data.right.artifact_id} @ r${data.right.revision} (${data.right.kind})`;
      status.textContent = data.identical ? root.dataset.identical : root.dataset.diffNote;
      for (const item of data.rows || []) {
        const row = document.createElement('tr');
        appendCell(row, item.ending ? `${item.marker} ${item.ending}` : item.marker);
        appendCell(row, item.left, true);
        appendCell(row, item.right, true);
        body.appendChild(row);
      }
    } catch (error) {
      if (!root.isConnected || state.compareSeq !== seq || error?.name === 'AbortError') return;
      status.textContent = root.dataset.error;
    }
  }

  async function runSearch(root, state) {
    state.searchController?.abort();
    const controller = new AbortController();
    state.searchController = controller;
    const seq = ++state.searchSeq;
    const feedback = root.querySelector('[data-similar-feedback]');
    const list = root.querySelector('[data-similar-list]');
    const truncated = root.querySelector('[data-similar-truncated]');
    const retry = root.querySelector('[data-similar-retry]');
    const findBtn = root.querySelector('[data-similar-find]');
    findBtn.disabled = true;
    retry.hidden = true;
    truncated.hidden = true;
    list.replaceChildren();
    feedback.textContent = root.dataset.loading;

    const params = new URLSearchParams({
      scope: root.dataset.scope,
      artifact: root.dataset.artifact,
      revision: root.dataset.revision,
      lang: root.dataset.lang || 'en',
    });
    try {
      const response = await fetch(`/dashboard/notes/similar?${params.toString()}`, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.searchSeq !== seq) return;
      if (response.status === 401 || response.status === 403) {
        clearDenied();
        return;
      }
      if (!response.ok) {
        feedback.textContent = root.dataset.error;
        retry.hidden = false;
        return;
      }
      const data = await response.json();
      if (!root.isConnected || state.searchSeq !== seq) return;
      truncated.hidden = !data.query_truncated;
      const items = data.suggestions || [];
      if (items.length === 0) {
        feedback.textContent = root.dataset.empty;
        return;
      }
      feedback.textContent = root.dataset.suggestionNote;
      for (const item of items) {
        const li = document.createElement('li');
        li.className = 'list-group-item';
        const header = document.createElement('div');
        header.className = 'small text-secondary mb-1';
        header.textContent = `${item.artifact_id} · r${item.revision} · ${item.kind}`;
        const preview = document.createElement('p');
        preview.className = 'small mb-2';
        preview.style.whiteSpace = 'pre-wrap';
        preview.textContent = item.text_preview;
        const actions = document.createElement('div');
        actions.className = 'd-flex gap-2 flex-wrap';
        const compareBtn = document.createElement('button');
        compareBtn.type = 'button';
        compareBtn.className = 'btn btn-sm';
        compareBtn.textContent = root.dataset.compareBtn;
        compareBtn.addEventListener('click', () => runCompare(root, state, item.artifact_id, item.revision));
        const link = document.createElement('a');
        link.className = 'btn btn-sm';
        link.href = item.detail_url;
        link.textContent = root.dataset.openRevision;
        actions.appendChild(compareBtn);
        actions.appendChild(link);
        li.appendChild(header);
        li.appendChild(preview);
        li.appendChild(actions);
        list.appendChild(li);
      }
    } catch (error) {
      if (!root.isConnected || state.searchSeq !== seq || error?.name === 'AbortError') return;
      feedback.textContent = root.dataset.error;
      retry.hidden = false;
    } finally {
      if (root.isConnected && state.searchSeq === seq) {
        findBtn.disabled = false;
      }
    }
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        clearAll(root, state);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-similar-memories]').forEach(root => {
      if (instances.has(root)) return;
      const state = {searchController: null, compareController: null, searchSeq: 0, compareSeq: 0};
      instances.set(root, state);
      root.querySelector('[data-similar-find]').addEventListener('click', () => runSearch(root, state));
      root.querySelector('[data-similar-retry]').addEventListener('click', () => runSearch(root, state));
      root.querySelector('[data-similar-close]').addEventListener('click', () => clearComparison(root, state));
    });
  }

  function beforeNavigation({detail}) {
    const {xhr, path, pathInfo, target} = detail;
    const requestPath = path || pathInfo?.finalRequestPath || pathInfo?.requestPath;
    if (!requestPath) return;
    const url = new URL(requestPath, location.href);
    // A late note swap would replace the denied panels with the previous session's detail.
    if (xhr && url.pathname === '/dashboard/notes') {
      pendingNotes.add(xhr);
      xhr.addEventListener('loadend', () => pendingNotes.delete(xhr), {once: true});
    }
    for (const [root, state] of instances) {
      if (!target?.contains(root)) continue;
      const nextScope = url.searchParams.get('scope');
      if (url.searchParams.has('scope') && nextScope !== root.dataset.scope) {
        clearAll(root, state);
      }
    }
  }

  document.addEventListener('powercontext:access-denied', clearDenied);
  document.addEventListener('htmx:responseError', event => {
    if ([401, 403].includes(event.detail.xhr?.status)) clearDenied();
  });
  document.addEventListener('htmx:beforeRequest', beforeNavigation);
  document.addEventListener('htmx:historyCacheMiss', beforeNavigation);
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      clearAll(root, state);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) {
      clearAll(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
