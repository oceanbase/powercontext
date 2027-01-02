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
// Context preview page controller. Untrusted text is only ever inserted as text nodes.
(() => {
  const S = window.PowerContextPreviewState;
  const REQUEST_TIMEOUT_MS = 25000;
  const RESULT_SLOTS = ['status', 'bytes', 'receipt-status', 'selected-count', 'empty-explanation', 'text-bytes',
    'content', 'copy-status', 'receipt-notice', 'selected-body', 'omitted-body', 'meta'];
  const RESULT_DATA = ['resultStatus', 'actualBytes', 'budgetBytes', 'receiptStatus', 'emptyKind'];
  const HIDDEN_PANELS = ['stale', 'result', 'empty-explanation', 'text-card', 'receipt-notice', 'receipt-details'];
  const FIELD_SLOTS = {query: 'query', max_bytes: 'budget', families: 'families'};
  const BANNERS = {denied: 'denied_403', not_found: 'not_found', invalid_request: 'invalid_request'};
  let view = null; // {root, config, labels, controller, signature, raw} for the mounted page
  let historyXhr = null; // latest htmx history-restore request; superseded ones are aborted

  const slot = (v, name) => v.root.querySelector(`[data-preview-${name}]`);
  const format = (template, vars) => String(template || '').replace(/\{(\w+)\}/g, (_, key) => String(vars[key] ?? ''));
  const familyKey = family => (family === 'atomic-memory' ? 'memory' : family.replace(/-/g, '_'));
  const familyLabel = (L, family) => L[`preview_family_${familyKey(family)}`] || family;
  const reasonLabel = (L, reason) => L[`context_omit_${reason}`] || reason;

  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children);
    return node;
  }

  function emptyRow(text, colSpan) {
    return el('tr', '', Object.assign(el('td', 'text-secondary', text), {colSpan}));
  }

  function link(href, text, className) {
    const node = Object.assign(el('a', className, text), {href});
    node.setAttribute('hx-boost', 'false');
    return node;
  }

  function fill(v, name, children, data = {}) {
    const node = slot(v, name);
    node.replaceChildren(...children);
    Object.assign(node.dataset, data);
    return node;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Clipboard API is unavailable or denied; fall back to a selection copy.
    }
    const helper = Object.assign(document.createElement('textarea'), {value: text, readOnly: true});
    helper.style.cssText = 'position:fixed;top:-9999px;opacity:0';
    document.body.append(helper);
    helper.select();
    try {
      return document.execCommand('copy');
    } catch {
      return false;
    } finally {
      helper.remove();
    }
  }

  function readInputs(v) {
    return {
      scopeId: v.config.scope_id,
      query: slot(v, 'query').value,
      families: Array.from(v.root.querySelectorAll('[data-preview-family]:checked'), input => input.value),
      budgetRaw: slot(v, 'budget').value,
    };
  }

  function clearFieldErrors(v) {
    v.root.querySelectorAll('[data-error-for]').forEach(node => Object.assign(node, {textContent: '', hidden: true}));
    for (const node of v.root.querySelectorAll('.is-invalid')) {
      node.classList.remove('is-invalid');
      node.removeAttribute('aria-invalid');
    }
  }

  function showFieldErrors(v, errors) {
    clearFieldErrors(v);
    let first = null;
    for (const [field, code] of Object.entries(errors)) {
      const target =
        v.root.querySelector(`[data-error-for="${field}"]`) || v.root.querySelector('[data-error-for="form"]');
      target.textContent = v.labels[`preview_error_${code}`] || v.labels.preview_error_invalid_request;
      target.hidden = false;
      const input = FIELD_SLOTS[field] && slot(v, FIELD_SLOTS[field]);
      if (!input) continue;
      input.classList.add('is-invalid');
      if (field !== 'families') input.setAttribute('aria-invalid', 'true');
      first ||= field === 'families' ? input.querySelector('input') : input;
    }
    first?.focus();
  }

  function clearError(v) {
    const banner = slot(v, 'error');
    banner.hidden = true;
    delete banner.dataset.errorKind;
    delete banner.dataset.errorStatus;
    banner.replaceChildren();
  }

  function showError(v, outcome) {
    const L = v.labels;
    const signIn = outcome.kind === 'denied' && outcome.status === 401;
    const key = `preview_${signIn ? 'denied_401' : BANNERS[outcome.kind] || 'service_failure'}`;
    const banner = slot(v, 'error');
    banner.className = `alert mb-3 ${outcome.kind === 'denied' ? 'alert-danger' : 'alert-warning'}`;
    banner.dataset.errorKind = outcome.kind;
    if (outcome.status) banner.dataset.errorStatus = String(outcome.status);
    banner.replaceChildren(el('h3', 'alert-title', L[`${key}_title`]), el('p', 'mb-0', L[`${key}_body`]));
    if (signIn && v.config.login_url) {
      const signInLink = link(v.config.login_url, L.preview_sign_in_again, 'btn btn-sm btn-outline-danger');
      banner.append(el('div', 'mt-2', signInLink));
    }
    if (outcome.requestId) {
      const requestId = el('code', '', outcome.requestId);
      banner.append(el('p', 'small text-secondary mt-2 mb-0', `${L.context_request_id}: `, requestId));
    }
    banner.hidden = false;
  }

  function clearResult(v) {
    v.signature = null;
    v.raw = null;
    for (const name of RESULT_SLOTS) {
      const node = fill(v, name, []);
      for (const key of RESULT_DATA) delete node.dataset[key];
    }
    for (const name of HIDDEN_PANELS) slot(v, name).hidden = true;
    slot(v, 'result').classList.remove('is-stale');
  }

  function setBusy(v, busy) {
    slot(v, 'submit').disabled = busy;
    slot(v, 'submit-label').textContent = busy ? v.labels.preview_submitting : v.labels.preview_submit;
    slot(v, 'spinner').hidden = !busy;
    if (busy) v.root.setAttribute('aria-busy', 'true');
    else v.root.removeAttribute('aria-busy');
  }

  function cancel(v) {
    v.controller?.abort();
    v.controller = null;
    setBusy(v, false);
  }

  function reset(v) {
    cancel(v);
    clearFieldErrors(v);
    clearError(v);
    clearResult(v);
    slot(v, 'query').value = '';
    slot(v, 'budget').value = String(v.config.default_bytes);
    for (const box of v.root.querySelectorAll('[data-preview-family]')) box.checked = box.value === 'memory';
  }

  function selectedRows(v, items) {
    const L = v.labels;
    if (items.length === 0) return [emptyRow(L.preview_selected_empty, 4)];
    return items.map(item => {
      const id = item.url?.startsWith('/dashboard/') ? link(item.url, item.artifact_id) : item.artifact_id;
      const source = el('td', 'context-preview-reference',
        el('span', 'badge bg-blue-lt me-1', familyLabel(L, item.kind)),
        el('code', 'small', item.kind),
        el('div', 'mt-1', id));
      if (item.scope_id && item.scope_id !== v.config.scope_id) {
        source.append(el('div', 'small text-secondary', `${L.preview_scope_prefix}: ${item.scope_id}`));
      }
      const revision = el('code', '', `@${item.revision}`);
      revision.dataset.selectedRevision = String(item.revision);
      const truncated = el('span', `badge ${item.truncated ? 'bg-yellow-lt' : 'bg-green-lt'}`,
        item.truncated ? L.context_truncated : L.context_full);
      truncated.dataset.selectedTruncated = String(Boolean(item.truncated));
      const bytes = `${item.rendered_bytes} B`;
      const row = el('tr', '', source, el('td', '', revision), el('td', '', bytes), el('td', '', truncated));
      row.dataset.selectedKind = item.kind;
      return row;
    });
  }

  function omittedRows(v, groups) {
    const L = v.labels;
    if (groups.length === 0) return [emptyRow(L.preview_omitted_empty, 3)];
    return groups.map(group => {
      const count = el('td', '', el('span', '', String(group.count)));
      if (group.reason === 'not_retrieved') {
        count.append(el('span', 'small text-secondary ms-1', `(${L.preview_not_retrieved_marker})`));
      }
      const row = el('tr', '',
        el('td', '', el('span', 'me-1', familyLabel(L, group.family)), el('code', 'small', group.family)),
        el('td', '', el('span', 'me-1', reasonLabel(L, group.reason)), el('code', 'small', group.reason)),
        count);
      Object.assign(row.dataset, {omissionFamily: group.family, omissionReason: group.reason});
      return row;
    });
  }

  function renderEmptyExplanation(v, data) {
    const L = v.labels;
    const {kind, reasons = []} = data.empty_explanation || {kind: 'unknown'};
    const list = reasons.map(item => `${reasonLabel(L, item.reason)} (${item.reason}) × ${item.count}`).join(', ');
    const messages = {
      budget_omitted: format(L.preview_empty_budget_omitted, {reasons: list}),
      candidates_omitted: format(L.preview_empty_candidates_omitted, {reasons: list}),
      no_matches: L.preview_empty_no_matches,
    };
    const fallback =
      data.receipt_status === 'unavailable' ? L.preview_empty_unknown_no_receipt : L.preview_empty_unknown;
    const box = fill(v, 'empty-explanation', [el('p', 'mb-0', messages[kind] || fallback)], {emptyKind: kind});
    box.className = `alert mb-3 ${kind === 'budget_omitted' ? 'alert-warning' : 'alert-info'}`;
    box.hidden = false;
  }

  function renderResult(v, data, signature) {
    const L = v.labels;
    const ready = data.status === 'ready';
    const bytes = ready ? new TextEncoder().encode(data.content).length : 0;
    const receipt = data.receipt_status === 'available' ? data.receipt : null;
    clearResult(v);
    v.signature = signature;
    v.raw = ready ? data.content : null;
    fill(v, 'status', [el('span', `badge ${ready ? 'bg-green-lt' : 'bg-secondary-lt'}`,
      ready ? L.preview_status_ready : L.preview_status_empty)], {resultStatus: data.status});
    fill(v, 'bytes', [format(L.preview_bytes_of_budget, {actual: bytes, budget: data.requested_max_bytes})],
      {actualBytes: String(bytes), budgetBytes: String(data.requested_max_bytes)});
    const receiptText = L[`preview_receipt_${data.receipt_status}`] || L.preview_receipt_unavailable;
    fill(v, 'receipt-status', [el('span', `badge ${receipt ? 'bg-green-lt' : 'bg-yellow-lt'}`, receiptText)],
      {receiptStatus: data.receipt_status});
    fill(v, 'selected-count', [receipt ? String(receipt.selected.length) : L.unknown_value]);
    if (ready) {
      fill(v, 'content', [data.content]);
      fill(v, 'text-bytes', [format(L.preview_bytes_exact, {actual: bytes})]);
    } else {
      renderEmptyExplanation(v, data);
    }
    slot(v, 'text-card').hidden = !ready;
    if (receipt) {
      fill(v, 'selected-body', selectedRows(v, receipt.selected));
      fill(v, 'omitted-body', omittedRows(v, receipt.omitted));
    } else {
      fill(v, 'receipt-notice', [data.receipt_status === 'invalid' ? L.preview_receipt_invalid_notice
        : L.preview_receipt_unavailable_notice]).hidden = false;
    }
    slot(v, 'receipt-details').hidden = !receipt;
    const ids = [[L.preview_receipt_id, data.receipt?.receipt_id], [L.context_request_id, data.request_id]];
    fill(v, 'meta', ids.filter(([, id]) => id).map(([label, id]) => el('span', '', `${label}: `, el('code', '', id))));
    slot(v, 'result').hidden = false;
  }

  function onInput(v) {
    clearFieldErrors(v);
    clearError(v);
    if (v.controller) cancel(v);
    if (v.signature === null) return;
    const stale = S.snapshotSignature(readInputs(v)) !== v.signature;
    slot(v, 'stale').hidden = !stale;
    slot(v, 'result').classList.toggle('is-stale', stale);
  }

  async function postPreview(url, payload, signal) {
    try {
      const headers = {'Content-Type': 'application/json'};
      const body = JSON.stringify(payload);
      const init = {method: 'POST', credentials: 'same-origin', cache: 'no-store', headers, body, signal};
      const response = await fetch(url, init);
      return S.classifyHttpOutcome({status: response.status, body: await response.json().catch(() => null)});
    } catch {
      return S.classifyHttpOutcome({networkError: true});
    }
  }

  async function submit(v, event) {
    event.preventDefault();
    if (v.controller) return;
    const inputs = readInputs(v);
    const validation = S.validateInputs(inputs, v.config);
    if (!validation.ok) return showFieldErrors(v, validation.errors);
    clearFieldErrors(v);
    clearError(v);
    const controller = new AbortController();
    v.controller = controller;
    setBusy(v, true);
    // A timeout aborts the fetch but keeps this request current, so it surfaces as a service failure.
    const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    const outcome = await postPreview(v.config.run_url, validation.payload, controller.signal);
    clearTimeout(timer);
    // Cancelled by an input edit, reset, navigation, or session expiry: drop the late response.
    if (v.controller !== controller || !v.root.isConnected) return;
    v.controller = null;
    setBusy(v, false);
    if (outcome.kind === 'validation') return showFieldErrors(v, outcome.fields);
    if (outcome.kind !== 'success') {
      clearResult(v);
      return showError(v, outcome);
    }
    if (outcome.data.scope_id === v.config.scope_id) renderResult(v, outcome.data, S.snapshotSignature(inputs));
  }

  function bind(v) {
    const form = v.root.querySelector('[data-context-preview-form]');
    form.addEventListener('submit', event => void submit(v, event));
    form.addEventListener('input', () => onInput(v));
    form.addEventListener('change', () => onInput(v));
    v.root.querySelectorAll('[data-budget-preset]').forEach(button => button.addEventListener('click', () => {
      slot(v, 'budget').value = button.dataset.budgetPreset;
      onInput(v);
    }));
    slot(v, 'reset').addEventListener('click', () => reset(v));
    slot(v, 'copy').addEventListener('click', async () => {
      if (typeof v.raw !== 'string') return;
      const copied = await copyText(v.raw);
      slot(v, 'copy-status').textContent = copied ? v.labels.preview_copy_success : v.labels.preview_copy_failed;
    });
  }

  function unmount() {
    view?.controller?.abort();
    view = null;
  }

  function mount() {
    if (view && !view.root.isConnected) unmount();
    const root = document.querySelector('[data-context-preview]');
    if (!root || root === view?.root) return;
    unmount();
    const config = JSON.parse(root.querySelector('[data-preview-config]').textContent);
    view = {root, config, labels: config.labels, controller: null, signature: null, raw: null};
    bind(view);
    // Start clean on every mount, including Back/Forward history restores.
    reset(view);
  }

  function resetView() {
    if (view) reset(view);
  }

  function abortHistoryXhr() {
    const xhr = historyXhr;
    historyXhr = null;
    xhr?.abort();
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const {target, pathInfo, xhr} = event.detail;
    const path = pathInfo?.finalRequestPath || pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    let navigating = target?.id === 'workspace';
    if (view && target?.contains(view.root)) {
      const scope = url.searchParams.get('scope');
      if (url.pathname !== location.pathname || (scope !== null && scope !== view.config.scope_id)) {
        navigating = true;
        reset(view);
      }
    }
    if (navigating && historyXhr && xhr !== historyXhr) abortHistoryXhr();
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    if (view && event.detail.elt.contains(view.root)) unmount();
  });

  document.addEventListener('htmx:historyCacheMiss', event => {
    resetView();
    const xhr = event.detail?.xhr || null;
    if (historyXhr !== xhr) abortHistoryXhr();
    historyXhr = xhr;
    xhr?.addEventListener('loadend', () => {
      if (historyXhr === xhr) historyXhr = null;
    }, {once: true});
  });

  document.addEventListener('htmx:historyCacheMissLoad', event => {
    if (event.detail?.xhr === historyXhr) historyXhr = null;
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const xhr = event.detail?.xhr;
    if (!xhr || xhr !== historyXhr) return;
    historyXhr = null;
    resetView();
    // Lost access or a server-rendered error page: reload so the Dashboard renders sign-in instead of stale content.
    if (xhr.status === 401 || xhr.status === 403 || xhr.getResponseHeader('X-Dashboard-HTML') === '1') {
      window.location.replace(location.href);
    }
  });

  document.addEventListener('dashboard:session-expired', () => {
    if (view && !view.root.isConnected) unmount();
    if (!view) return;
    cancel(view);
    clearFieldErrors(view);
    clearResult(view);
    showError(view, {kind: 'denied', status: 401, requestId: null});
  });

  document.addEventListener('htmx:beforeHistorySave', resetView);
  window.addEventListener('popstate', resetView);
  window.addEventListener('pageshow', event => event.persisted && resetView());
  document.addEventListener('htmx:afterSwap', mount);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
