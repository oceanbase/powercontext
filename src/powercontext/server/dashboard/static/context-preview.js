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
  const FAMILY_ORDER = ['memory', 'experience', 'profile', 'topic-memory'];
  const MIN_BUDGET = 512;
  const MAX_BUDGET = 32768;

  function validate(root) {
    const query = root.querySelector('[data-preview-query]').value;
    const families = FAMILY_ORDER.filter(name => {
      const input = root.querySelector(`[data-preview-family="${name}"]`);
      return input && input.checked;
    });
    const budgetRaw = root.querySelector('[data-preview-budget]').value.trim();
    const errors = [];
    if (!query.trim()) errors.push(root.dataset.errBlankQuery);
    if (families.length === 0) errors.push(root.dataset.errNoFamily);
    const budget = /^\d+$/.test(budgetRaw) ? Number(budgetRaw) : NaN;
    if (!Number.isSafeInteger(budget) || budget < MIN_BUDGET || budget > MAX_BUDGET) {
      errors.push(root.dataset.errInvalidBudget);
    }
    return {errors, query, families, maxBytes: budget};
  }

  function clearResult(root, state) {
    state.exactContent = null;
    state.hasResult = false;
    root.querySelector('[data-preview-result]').hidden = true;
    root.querySelector('[data-preview-stale]').hidden = true;
    root.querySelector('[data-preview-copy-status]').textContent = '';
    root.querySelector('[data-preview-content]').textContent = '';
    root.querySelector('[data-preview-bytes]').textContent = '';
    root.querySelector('[data-preview-selected-body]').replaceChildren();
    root.querySelector('[data-preview-omitted-body]').replaceChildren();
    root.querySelector('[data-preview-receipt-panel]').hidden = true;
    root.querySelector('[data-preview-no-receipt]').hidden = true;
    root.querySelector('[data-preview-empty]').hidden = true;
    root.querySelector('[data-preview-error-box]').hidden = true;
    root.querySelector('[data-preview-copy]').hidden = true;
  }

  function cancelPending(root, state) {
    state.seq += 1;
    state.controller?.abort();
    state.controller = null;
    root.querySelector('[data-preview-submit]').disabled = false;
    root.removeAttribute('aria-busy');
  }

  function markStale(root, state) {
    if (state.controller) cancelPending(root, state);
    if (!state.hasResult) return;
    root.querySelector('[data-preview-stale]').hidden = false;
  }

  function renderError(root, state, message) {
    clearResult(root, state);
    const box = root.querySelector('[data-preview-error-box]');
    box.textContent = message;
    box.hidden = false;
  }

  function clearDenied() {
    for (const [root, state] of instances) {
      cancelPending(root, state);
      renderError(root, state, root.dataset.errDenied);
    }
  }

  function appendCell(row, text) {
    const cell = document.createElement('td');
    cell.textContent = text;
    row.appendChild(cell);
  }

  function renderResult(root, state, data) {
    clearResult(root, state);
    state.hasResult = true;
    root.querySelector('[data-preview-result]').hidden = false;
    root.querySelector('[data-preview-bytes]').textContent =
      `${data.content_bytes} / ${data.requested_max_bytes} B`;

    const copyButton = root.querySelector('[data-preview-copy]');
    if (data.outcome === 'ready' && typeof data.content === 'string') {
      state.exactContent = data.content;
      root.querySelector('[data-preview-content]').textContent = data.content;
      copyButton.hidden = false;
    } else {
      const emptyBox = root.querySelector('[data-preview-empty]');
      if (data.empty_reason === 'budget_omitted') {
        emptyBox.textContent = root.dataset.emptyBudget;
      } else if (data.empty_reason === 'no_matches') {
        emptyBox.textContent = root.dataset.emptyNoMatches;
      } else if (data.empty_reason === 'omitted') {
        emptyBox.textContent = root.dataset.emptyOmitted;
      } else {
        emptyBox.textContent = root.dataset.emptyUnknown;
      }
      emptyBox.hidden = false;
    }

    if (!data.receipt_available) {
      root.querySelector('[data-preview-no-receipt]').hidden = false;
      return;
    }
    const receiptPanel = root.querySelector('[data-preview-receipt-panel]');
    receiptPanel.hidden = false;
    const selectedBody = root.querySelector('[data-preview-selected-body]');
    for (const item of data.selected || []) {
      const row = document.createElement('tr');
      appendCell(row, item.kind);
      appendCell(row, item.source_scope_id || '—');
      appendCell(row, item.artifact_id || '—');
      appendCell(row, item.revision === null || item.revision === undefined ? '—' : String(item.revision));
      appendCell(row, item.rendered_bytes === null || item.rendered_bytes === undefined ? '—' : `${item.rendered_bytes} B`);
      appendCell(row, item.truncated ? root.dataset.yes : root.dataset.no);
      selectedBody.appendChild(row);
    }
    const omittedBody = root.querySelector('[data-preview-omitted-body]');
    for (const item of data.omitted || []) {
      const row = document.createElement('tr');
      appendCell(row, item.family);
      appendCell(row, item.reason);
      appendCell(row, String(item.count));
      omittedBody.appendChild(row);
    }
  }

  async function submit(root, state, event) {
    event.preventDefault();
    const validationBox = root.querySelector('[data-preview-validation]');
    const scopePicker = document.querySelector('#scope');
    if (scopePicker && scopePicker.value !== root.dataset.scope) {
      validationBox.textContent = root.dataset.errScopeMismatch || root.dataset.errFailed;
      validationBox.hidden = false;
      cancelPending(root, state);
      return;
    }
    const {errors, query, families, maxBytes} = validate(root);
    if (errors.length > 0) {
      validationBox.textContent = errors.join(' ');
      validationBox.hidden = false;
      return;
    }
    validationBox.hidden = true;
    validationBox.textContent = '';

    state.controller?.abort();
    const controller = new AbortController();
    state.controller = controller;
    const seq = ++state.seq;
    const submitBtn = root.querySelector('[data-preview-submit]');
    submitBtn.disabled = true;
    root.setAttribute('aria-busy', 'true');

    try {
      const response = await fetch('/dashboard/context-preview', {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          scope_id: root.dataset.scope,
          query,
          families,
          max_bytes: maxBytes,
        }),
        signal: controller.signal,
      });
      if (!root.isConnected || state.seq !== seq) return;
      if (response.status === 401 || response.status === 403) {
        clearDenied();
        return;
      }
      if (response.status === 422) {
        const validation = await response.json().catch(() => null);
        if (!root.isConnected || state.seq !== seq) return;
        if (validation?.code === 'context_assembly_entry_limit') {
          renderError(root, state, root.dataset.errAssemblyLimit || root.dataset.errFailed);
          return;
        }
        renderError(root, state, root.dataset.errFailed);
        return;
      }
      if (!response.ok) {
        renderError(root, state, root.dataset.errFailed);
        return;
      }
      const data = await response.json();
      if (!root.isConnected || state.seq !== seq) return;
      renderResult(root, state, data);
    } catch (error) {
      if (!root.isConnected || state.seq !== seq || error?.name === 'AbortError') return;
      renderError(root, state, root.dataset.errFailed);
    } finally {
      if (root.isConnected && state.seq === seq) {
        state.controller = null;
        submitBtn.disabled = false;
        root.removeAttribute('aria-busy');
      }
    }
  }

  function resetAll(root, state) {
    cancelPending(root, state);
    root.querySelector('[data-preview-query]').value = '';
    root.querySelector('[data-preview-budget]').value = root.dataset.defaultBudget || '4096';
    for (const family of FAMILY_ORDER) {
      const box = root.querySelector(`[data-preview-family="${family}"]`);
      if (box) box.checked = true;
    }
    const validationBox = root.querySelector('[data-preview-validation]');
    validationBox.hidden = true;
    validationBox.textContent = '';
    clearResult(root, state);
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        state.controller?.abort();
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-context-preview]').forEach(root => {
      if (instances.has(root)) return;
      const state = {controller: null, seq: 0, exactContent: null, hasResult: false};
      instances.set(root, state);
      root.querySelector('[data-preview-form]').addEventListener('submit', event => submit(root, state, event));
      root.querySelector('[data-preview-query]').addEventListener('input', () => markStale(root, state));
      root.querySelector('[data-preview-budget]').addEventListener('input', () => markStale(root, state));
      for (const family of FAMILY_ORDER) {
        const box = root.querySelector(`[data-preview-family="${family}"]`);
        if (box) box.addEventListener('change', () => markStale(root, state));
      }
      root.querySelector('[data-preview-copy]').addEventListener('click', async () => {
        if (typeof state.exactContent !== 'string') return;
        const seq = state.seq;
        const status = root.querySelector('[data-preview-copy-status]');
        try {
          await navigator.clipboard.writeText(state.exactContent);
          if (state.seq === seq) status.textContent = root.dataset.copied;
        } catch {
          if (state.seq === seq) status.textContent = root.dataset.copyFailed;
        }
      });
    });
  }

  document.addEventListener('powercontext:access-denied', clearDenied);
  document.addEventListener('htmx:responseError', event => {
    if ([401, 403].includes(event.detail.xhr?.status)) clearDenied();
  });
  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const nextScope = url.searchParams.get('scope');
      if (url.searchParams.has('scope') && nextScope !== root.dataset.scope) {
        resetAll(root, state);
      }
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      resetAll(root, state);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) {
      resetAll(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
