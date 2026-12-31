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

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function clearRegion(node) {
    if (!node) return;
    node.replaceChildren();
    node.hidden = true;
  }

  function abortControllers(state) {
    state.searchController?.abort();
    state.searchController = null;
    state.compareController?.abort();
    state.compareController = null;
  }

  function resetInstance(root, state, { keepFeedback = false } = {}) {
    abortControllers(state);
    state.lastCompare = null;
    clearRegion(root.querySelector('[data-similar-notice]'));
    clearRegion(root.querySelector('[data-similar-results]'));
    clearRegion(root.querySelector('[data-similar-compare]'));
    if (!keepFeedback) {
      clearRegion(root.querySelector('[data-similar-feedback]'));
    }
    const searchBtn = root.querySelector('[data-similar-search]');
    if (searchBtn) searchBtn.disabled = false;
    root.removeAttribute('aria-busy');
  }

  function renderFeedback(root, message, { alert = false, retry = null } = {}) {
    const box = root.querySelector('[data-similar-feedback]');
    if (!box) return;
    box.replaceChildren();
    if (!message) {
      box.hidden = true;
      return;
    }
    const container = el('div', alert ? 'alert alert-warning py-2 px-3 mb-0 d-flex flex-wrap align-items-center justify-content-between gap-2' : 'small text-secondary mb-0');
    if (alert) container.setAttribute('role', 'alert');
    else container.setAttribute('role', 'status');
    container.append(el('span', '', message));
    if (retry) {
      const btn = el('button', 'btn btn-sm', root.dataset.retryLabel || 'Retry');
      btn.type = 'button';
      btn.setAttribute('data-similar-retry', '');
      btn.addEventListener('click', retry);
      container.append(btn);
    }
    box.append(container);
    box.hidden = false;
  }

  function invalidateScope(targetScope, status, sourceRoot = null, retry = null) {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        abortControllers(state);
        instances.delete(root);
        continue;
      }
      const match = status === 401 || !targetScope || state.scope === targetScope;
      if (!match) continue;
      const isSource = sourceRoot !== null && root === sourceRoot;
      resetInstance(root, state, { keepFeedback: false });
      if (isSource) {
        renderFeedback(root, root.dataset.denied, { alert: true, retry });
      }
    }
  }

  function clearAllInstances() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        abortControllers(state);
        instances.delete(root);
        continue;
      }
      resetInstance(root, state);
    }
  }

  function emitAccessDenied(scope, status, sourceRoot, retry) {
    document.dispatchEvent(new CustomEvent('powercontext:access-denied', {
      detail: { scope: scope || '', status, sourceRoot, retry },
    }));
  }

  function buildMetaHeader(roleLabel, side, revisionLabel) {
    const th = el('th', 'memory-compare-col');
    th.scope = 'col';
    const top = el('div', 'd-flex flex-wrap align-items-center justify-content-between gap-1 mb-1');
    top.append(el('span', 'fw-semibold', roleLabel));
    top.append(el('span', 'badge bg-secondary-lt', `${revisionLabel} ${side.revision}`));
    const details = el('div', 'd-flex flex-wrap align-items-center gap-2 small text-secondary');
    const idNode = el('code', 'memory-compare-id', side.artifact_id);
    idNode.setAttribute('data-compare-artifact-id', '');
    details.append(idNode);
    if (side.kind_label) {
      details.append(el('span', 'memory-compare-kind', side.kind_label));
    }
    th.append(top, details);
    return th;
  }

  function buildDiffCell(root, cell, sideName) {
    const td = el('td', 'memory-diff-cell');
    if (!cell) {
      td.classList.add('memory-diff-empty');
      td.setAttribute('aria-label', '');
      return td;
    }
    td.classList.add(`memory-diff-${cell.kind}`);
    const row = el('div', 'memory-diff-row');
    row.append(el('span', 'memory-diff-line', String(cell.line)));
    const marker = el('span', 'memory-diff-marker');
    marker.setAttribute('aria-hidden', 'true');
    marker.textContent = cell.marker;
    row.append(marker);
    const srText = cell.marker === '-'
      ? root.dataset.compareRemoved
      : cell.marker === '+'
        ? root.dataset.compareAdded
        : root.dataset.compareUnchanged;
    row.append(el('span', 'visually-hidden', `${srText}: `));
    const textWrap = el('span', 'memory-diff-text');
    textWrap.setAttribute('data-compare-side', sideName);
    for (const seg of cell.segments || []) {
      if (seg.kind === 'remove') {
        textWrap.append(el('del', 'memory-diff-del', seg.text));
      } else if (seg.kind === 'add') {
        textWrap.append(el('ins', 'memory-diff-ins', seg.text));
      } else {
        textWrap.append(document.createTextNode(seg.text));
      }
    }
    row.append(textWrap);
    td.append(row);
    return td;
  }

  function renderComparison(root, state, data, triggerButton) {
    const panel = root.querySelector('[data-similar-compare]');
    if (!panel) return;
    panel.replaceChildren();
    const card = el('div', 'card');
    const header = el('div', 'card-header d-flex flex-wrap align-items-center justify-content-between gap-2 py-2');
    const titleGroup = el('div', 'd-flex flex-wrap align-items-center gap-2');
    titleGroup.append(el('h3', 'card-title h4 mb-0', root.dataset.compareHeading));
    const statusBadge = el(
      'span',
      data.identical ? 'memory-compare-badge memory-compare-badge-identical' : 'memory-compare-badge memory-compare-badge-diff',
      data.identical ? `= ${root.dataset.compareIdentical}` : `± ${root.dataset.compareDifferent}`,
    );
    statusBadge.setAttribute('data-compare-status', data.identical ? 'identical' : 'different');
    titleGroup.append(statusBadge);
    const closeBtn = el('button', 'btn btn-sm', root.dataset.compareClose);
    closeBtn.type = 'button';
    closeBtn.setAttribute('data-compare-close', '');
    closeBtn.addEventListener('click', () => {
      state.compareController?.abort();
      state.compareController = null;
      state.lastCompare = null;
      clearRegion(panel);
      if (triggerButton?.isConnected) {
        triggerButton.focus();
      } else {
        root.querySelector('[data-similar-search]')?.focus();
      }
    });
    header.append(titleGroup, closeBtn);
    card.append(header);

    const wrap = el('div', 'table-responsive');
    const table = el('table', 'table table-bordered memory-compare-table mb-0');
    const thead = el('thead');
    const headRow = el('tr');
    const revLabel = root.dataset.revisionLabel || 'Revision';
    headRow.append(
      buildMetaHeader(root.dataset.compareCurrent, data.left, revLabel),
      buildMetaHeader(root.dataset.compareCandidate, data.right, revLabel),
    );
    thead.append(headRow);
    table.append(thead);

    const tbody = el('tbody');
    for (const rowData of data.rows || []) {
      const tr = el('tr');
      tr.append(
        buildDiffCell(root, rowData.left, 'left'),
        buildDiffCell(root, rowData.right, 'right'),
      );
      tbody.append(tr);
    }
    table.append(tbody);
    wrap.append(table);
    card.append(wrap);
    panel.append(card);
    panel.hidden = false;
  }

  function renderCompareError(root, state, message, candidate, triggerButton) {
    const panel = root.querySelector('[data-similar-compare]');
    if (!panel) return;
    panel.replaceChildren();
    const alertBox = el('div', 'alert alert-warning py-2 px-3 mb-0 d-flex flex-wrap align-items-center justify-content-between gap-2');
    alertBox.setAttribute('role', 'alert');
    alertBox.append(el('span', '', message));
    const actions = el('div', 'btn-list');
    const retryBtn = el('button', 'btn btn-sm', root.dataset.retryLabel || 'Retry');
    retryBtn.type = 'button';
    retryBtn.setAttribute('data-compare-retry', '');
    retryBtn.addEventListener('click', () => {
      void runCompare(root, state, candidate, triggerButton);
    });
    const closeBtn = el('button', 'btn btn-sm', root.dataset.compareClose);
    closeBtn.type = 'button';
    closeBtn.setAttribute('data-compare-close', '');
    closeBtn.addEventListener('click', () => {
      clearRegion(panel);
      if (triggerButton?.isConnected) triggerButton.focus();
    });
    actions.append(retryBtn, closeBtn);
    alertBox.append(actions);
    panel.append(alertBox);
    panel.hidden = false;
  }

  async function runCompare(root, state, candidate, triggerButton) {
    state.compareController?.abort();
    const controller = new AbortController();
    state.compareController = controller;
    state.lastCompare = candidate;
    const panel = root.querySelector('[data-similar-compare]');
    if (panel) {
      panel.replaceChildren(el('p', 'small text-secondary mb-0', root.dataset.compareLoading));
      panel.hidden = false;
    }
    const url = new URL(root.dataset.compareUrl, location.href);
    url.searchParams.set('right_artifact', candidate.artifact_id);
    url.searchParams.set('right_revision', String(candidate.revision));
    const deadline = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(url.pathname + url.search, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.compareController !== controller) return;
      if (response.status === 401 || response.status === 403) {
        emitAccessDenied(state.scope, response.status, root, () => {
          void runSearch(root, state);
        });
        return;
      }
      if (response.status === 404) {
        renderCompareError(root, state, root.dataset.compareUnavailable, candidate, triggerButton);
        return;
      }
      if (!response.ok) {
        renderCompareError(root, state, root.dataset.compareError, candidate, triggerButton);
        return;
      }
      const data = await response.json();
      if (!root.isConnected || state.compareController !== controller) return;
      if (data.scope !== state.scope) {
        renderCompareError(root, state, root.dataset.compareError, candidate, triggerButton);
        return;
      }
      renderComparison(root, state, data, triggerButton);
    } catch {
      if (!root.isConnected || state.compareController !== controller) return;
      renderCompareError(root, state, root.dataset.compareError, candidate, triggerButton);
    } finally {
      clearTimeout(deadline);
      if (state.compareController === controller) {
        state.compareController = null;
      }
    }
  }

  function renderCandidates(root, state, candidates) {
    const container = root.querySelector('[data-similar-results]');
    if (!container) return;
    container.replaceChildren();
    if (!candidates.length) {
      container.hidden = true;
      renderFeedback(root, root.dataset.empty, { alert: false });
      return;
    }
    clearRegion(root.querySelector('[data-similar-feedback]'));
    const list = el('div', 'list-group memory-similar-list');
    const revLabel = root.dataset.revisionLabel || 'Revision';
    for (const candidate of candidates) {
      const row = el('div', 'list-group-item memory-similar-item');
      row.setAttribute('data-similar-candidate', `${candidate.artifact_id}@${candidate.revision}`);
      const meta = el('div', 'd-flex flex-wrap align-items-center justify-content-between gap-2 mb-1');
      const leftMeta = el('div', 'd-flex flex-wrap align-items-center gap-2 small');
      if (candidate.kind_label) {
        leftMeta.append(el('span', 'text-secondary', candidate.kind_label));
      }
      const idNode = el('code', 'memory-compare-id', candidate.artifact_id);
      idNode.setAttribute('data-candidate-artifact-id', '');
      leftMeta.append(idNode);
      leftMeta.append(el('span', 'badge bg-secondary-lt', `${revLabel} ${candidate.revision}`));
      meta.append(leftMeta);

      const actions = el('div', 'btn-list');
      const compareBtn = el('button', 'btn btn-sm', root.dataset.compareLabel);
      compareBtn.type = 'button';
      compareBtn.setAttribute('data-compare-candidate', '');
      compareBtn.addEventListener('click', () => {
        void runCompare(root, state, candidate, compareBtn);
      });
      actions.append(compareBtn);
      if (typeof candidate.href === 'string' && candidate.href.startsWith('/dashboard/notes?')) {
        const link = el('a', 'btn btn-sm btn-ghost-secondary', root.dataset.openLabel);
        link.href = candidate.href;
        link.setAttribute('data-open-candidate', '');
        actions.append(link);
      }
      meta.append(actions);

      const preview = el('p', 'note-text small mb-0 mt-1', candidate.preview + (candidate.preview_truncated ? '…' : ''));
      row.append(meta, preview);
      list.append(row);
    }
    container.append(list);
    container.hidden = false;
  }

  async function runSearch(root, state) {
    state.searchController?.abort();
    state.compareController?.abort();
    state.compareController = null;
    state.lastCompare = null;
    clearRegion(root.querySelector('[data-similar-compare]'));
    clearRegion(root.querySelector('[data-similar-notice]'));
    const controller = new AbortController();
    state.searchController = controller;
    const searchBtn = root.querySelector('[data-similar-search]');
    if (searchBtn) searchBtn.disabled = true;
    root.setAttribute('aria-busy', 'true');
    renderFeedback(root, root.dataset.loading, { alert: false });
    const deadline = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(root.dataset.searchUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.searchController !== controller) return;
      if (response.status === 401 || response.status === 403) {
        emitAccessDenied(state.scope, response.status, root, () => {
          void runSearch(root, state);
        });
        return;
      }
      if (response.status === 404 || response.status === 409) {
        clearRegion(root.querySelector('[data-similar-results]'));
        renderFeedback(root, root.dataset.unavailable, {
          alert: true,
          retry: () => { void runSearch(root, state); },
        });
        return;
      }
      if (!response.ok) {
        clearRegion(root.querySelector('[data-similar-results]'));
        renderFeedback(root, root.dataset.error, {
          alert: true,
          retry: () => { void runSearch(root, state); },
        });
        return;
      }
      const data = await response.json();
      if (!root.isConnected || state.searchController !== controller) return;
      if (data.scope !== state.scope) {
        clearRegion(root.querySelector('[data-similar-results]'));
        renderFeedback(root, root.dataset.error, {
          alert: true,
          retry: () => { void runSearch(root, state); },
        });
        return;
      }
      const notice = root.querySelector('[data-similar-notice]');
      if (notice && data.query_truncated) {
        notice.textContent = (root.dataset.truncated || '').replace('{limit}', String(data.query_limit || 8192));
        notice.hidden = false;
      }
      renderCandidates(root, state, data.candidates || []);
    } catch {
      if (!root.isConnected || state.searchController !== controller) return;
      clearRegion(root.querySelector('[data-similar-results]'));
      renderFeedback(root, root.dataset.error, {
        alert: true,
        retry: () => { void runSearch(root, state); },
      });
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.searchController === controller) {
        state.searchController = null;
        if (searchBtn) searchBtn.disabled = false;
        root.removeAttribute('aria-busy');
      }
    }
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        abortControllers(state);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-memory-similar]').forEach(root => {
      if (instances.has(root)) return;
      const state = {
        scope: root.dataset.scope || '',
        artifact: root.dataset.artifact || '',
        revision: root.dataset.revision || '',
        searchController: null,
        compareController: null,
        lastCompare: null,
      };
      instances.set(root, state);
      root.querySelector('[data-similar-search]')?.addEventListener('click', () => {
        void runSearch(root, state);
      });
    });
  }

  document.addEventListener('powercontext:access-denied', event => {
    const detail = event.detail || {};
    invalidateScope(detail.scope || '', detail.status || 403, detail.sourceRoot || null, detail.retry || null);
  });

  document.addEventListener('htmx:beforeHistorySave', clearAllInstances);
  document.addEventListener('htmx:historyCacheMiss', clearAllInstances);
  document.addEventListener('htmx:historyCacheMissLoadError', clearAllInstances);

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    const nextScope = url.searchParams.get('scope');
    const nextArtifact = url.searchParams.get('artifact');
    const nextRevision = url.searchParams.get('revision');
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const scopeChanged = url.searchParams.has('scope') && nextScope !== state.scope;
      const recordChanged = (url.searchParams.has('artifact') && nextArtifact !== state.artifact)
        || (url.searchParams.has('revision') && nextRevision !== state.revision);
      if (url.pathname !== location.pathname || scopeChanged || recordChanged) {
        resetInstance(root, state);
      }
    }
  });

  document.addEventListener('htmx:responseError', event => {
    const status = event.detail.xhr?.status;
    if (status !== 401 && status !== 403) return;
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath || '';
    const scope = path ? new URL(path, location.href).searchParams.get('scope') || '' : '';
    invalidateScope(status === 401 ? '' : scope, status, null);
  });

  document.addEventListener('htmx:sendError', event => {
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      abortControllers(state);
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      abortControllers(state);
      instances.delete(root);
    }
  });

  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
