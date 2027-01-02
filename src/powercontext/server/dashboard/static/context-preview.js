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
  const REQUEST_TIMEOUT_MS = 25000;
  let activeHistoryXhr = null;

  function abortActiveHistoryXhr() {
    if (!activeHistoryXhr) return;
    const xhr = activeHistoryXhr;
    activeHistoryXhr = null;
    xhr.abort();
  }

  function formatTemplate(template, vars) {
    return String(template || '').replace(/\{(\w+)\}/g, (_, key) => (key in vars ? String(vars[key]) : ''));
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function familyLabel(family, labels) {
    const map = {
      memory: labels.preview_family_memory,
      'atomic-memory': labels.preview_family_memory,
      experience: labels.preview_family_experience,
      profile: labels.preview_family_profile,
      'topic-memory': labels.preview_family_topic_memory,
    };
    return map[family] || family;
  }

  function omissionReasonLabel(reason, labels) {
    return labels[`context_omit_${reason}`] || reason;
  }

  function formatOmissionList(reasons, labels) {
    return reasons
      .map(item => `${omissionReasonLabel(item.reason, labels)} (${item.reason}) × ${item.count}`)
      .join(', ');
  }

  async function copyExactText(rawText) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(rawText);
        return true;
      } catch {
        // Fall through to legacy selection copy when clipboard permission is unavailable.
      }
    }
    const helper = document.createElement('textarea');
    helper.value = rawText;
    helper.setAttribute('readonly', '');
    helper.style.position = 'fixed';
    helper.style.top = '-9999px';
    helper.style.opacity = '0';
    document.body.appendChild(helper);
    helper.select();
    helper.setSelectionRange(0, helper.value.length);
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch {
      copied = false;
    } finally {
      helper.remove();
    }
    return copied;
  }

  function readConfig(root) {
    const node = root.querySelector('[data-preview-config]');
    if (!node) return null;
    try {
      return JSON.parse(node.textContent || '{}');
    } catch {
      return null;
    }
  }

  function readInputs(root, config) {
    const queryEl = root.querySelector('[data-preview-query]');
    const budgetEl = root.querySelector('[data-preview-budget]');
    const families = Array.from(root.querySelectorAll('[data-preview-family]:checked')).map(input => input.value);
    return {
      scopeId: config.scope_id,
      query: queryEl ? queryEl.value : '',
      families,
      budgetRaw: budgetEl ? budgetEl.value : '',
    };
  }

  function clearFieldErrors(root) {
    root.querySelectorAll('[data-error-for]').forEach(node => {
      node.textContent = '';
      node.hidden = true;
    });
    root.querySelectorAll('.is-invalid').forEach(node => {
      node.classList.remove('is-invalid');
      node.removeAttribute('aria-invalid');
    });
  }

  function showFieldErrors(root, errors, labels) {
    clearFieldErrors(root);
    const errorMessages = {
      query_required: labels.preview_error_query_required,
      query_too_long: labels.preview_error_query_too_long,
      families_required: labels.preview_error_families_required,
      invalid_family: labels.preview_error_invalid_family,
      budget_required: labels.preview_error_budget_required,
      budget_invalid: labels.preview_error_budget_invalid,
      budget_range: labels.preview_error_budget_range,
      invalid_request: labels.preview_error_invalid_request,
    };

    let firstInvalid = null;
    for (const [field, code] of Object.entries(errors || {})) {
      const target = root.querySelector(`[data-error-for="${field}"]`) || root.querySelector('[data-error-for="form"]');
      if (target) {
        target.textContent = errorMessages[code] || labels.preview_error_invalid_request;
        target.hidden = false;
      }
      if (field === 'query') {
        const input = root.querySelector('[data-preview-query]');
        if (input) {
          input.classList.add('is-invalid');
          input.setAttribute('aria-invalid', 'true');
          firstInvalid = firstInvalid || input;
        }
      } else if (field === 'max_bytes') {
        const input = root.querySelector('[data-preview-budget]');
        if (input) {
          input.classList.add('is-invalid');
          input.setAttribute('aria-invalid', 'true');
          firstInvalid = firstInvalid || input;
        }
      } else if (field === 'families') {
        const fieldset = root.querySelector('[data-preview-families]');
        if (fieldset) {
          fieldset.classList.add('is-invalid');
          firstInvalid = firstInvalid || fieldset.querySelector('input');
        }
      }
    }
    if (firstInvalid && typeof firstInvalid.focus === 'function') {
      firstInvalid.focus();
    }
  }

  function clearErrorBanner(root) {
    const banner = root.querySelector('[data-preview-error]');
    if (!banner) return;
    banner.hidden = true;
    banner.removeAttribute('data-error-kind');
    banner.removeAttribute('data-error-status');
    banner.replaceChildren();
  }

  function showErrorBanner(root, outcome, config) {
    const banner = root.querySelector('[data-preview-error]');
    if (!banner) return;
    const {labels} = config;
    banner.className = 'alert mb-3 ' + (outcome.kind === 'denied' ? 'alert-danger' : 'alert-warning');
    banner.dataset.errorKind = outcome.kind;
    if (outcome.status) banner.dataset.errorStatus = String(outcome.status);
    banner.replaceChildren();

    let titleText = labels.preview_service_failure_title;
    let bodyText = labels.preview_service_failure_body;
    if (outcome.kind === 'denied' && outcome.status === 401) {
      titleText = labels.preview_denied_401_title;
      bodyText = labels.preview_denied_401_body;
    } else if (outcome.kind === 'denied') {
      titleText = labels.preview_denied_403_title;
      bodyText = labels.preview_denied_403_body;
    } else if (outcome.kind === 'not_found') {
      titleText = labels.preview_not_found_title;
      bodyText = labels.preview_not_found_body;
    } else if (outcome.kind === 'invalid_request') {
      titleText = labels.preview_invalid_request_title;
      bodyText = labels.preview_invalid_request_body;
    }

    banner.append(el('h3', 'alert-title', titleText));
    banner.append(el('p', 'mb-0', bodyText));

    if (outcome.kind === 'denied' && outcome.status === 401 && config.login_url) {
      const actions = el('div', 'mt-2');
      const signIn = el('a', 'btn btn-sm btn-outline-danger', labels.preview_sign_in_again);
      signIn.href = config.login_url;
      signIn.setAttribute('hx-boost', 'false');
      actions.append(signIn);
      banner.append(actions);
    }

    if (outcome.requestId) {
      const meta = el('p', 'small text-secondary mt-2 mb-0');
      meta.append(document.createTextNode(`${labels.context_request_id}: `));
      meta.append(el('code', '', outcome.requestId));
      banner.append(meta);
    }

    banner.hidden = false;
  }

  function clearResult(root, state) {
    state.lastSignature = null;
    state.rawContent = null;
    const staleBanner = root.querySelector('[data-preview-stale]');
    if (staleBanner) staleBanner.hidden = true;
    const resultRegion = root.querySelector('[data-preview-result]');
    if (!resultRegion) return;
    resultRegion.hidden = true;
    resultRegion.classList.remove('is-stale');

    const statusEl = resultRegion.querySelector('[data-preview-status]');
    if (statusEl) {
      statusEl.replaceChildren();
      delete statusEl.dataset.resultStatus;
    }
    const bytesEl = resultRegion.querySelector('[data-preview-bytes]');
    if (bytesEl) {
      bytesEl.textContent = '';
      delete bytesEl.dataset.actualBytes;
      delete bytesEl.dataset.budgetBytes;
    }
    const receiptStatusEl = resultRegion.querySelector('[data-preview-receipt-status]');
    if (receiptStatusEl) {
      receiptStatusEl.replaceChildren();
      delete receiptStatusEl.dataset.receiptStatus;
    }
    const selectedCountEl = resultRegion.querySelector('[data-preview-selected-count]');
    if (selectedCountEl) selectedCountEl.textContent = '';

    const emptyBox = resultRegion.querySelector('[data-preview-empty-explanation]');
    if (emptyBox) {
      emptyBox.hidden = true;
      emptyBox.replaceChildren();
      delete emptyBox.dataset.emptyKind;
    }
    const textCard = resultRegion.querySelector('[data-preview-text-card]');
    if (textCard) textCard.hidden = true;
    const textBytesBadge = resultRegion.querySelector('[data-preview-text-bytes]');
    if (textBytesBadge) textBytesBadge.textContent = '';
    const pre = resultRegion.querySelector('[data-preview-content]');
    if (pre) pre.textContent = '';
    const copyStatus = resultRegion.querySelector('[data-preview-copy-status]');
    if (copyStatus) copyStatus.textContent = '';

    const receiptNotice = resultRegion.querySelector('[data-preview-receipt-notice]');
    if (receiptNotice) {
      receiptNotice.hidden = true;
      receiptNotice.textContent = '';
    }
    const receiptDetails = resultRegion.querySelector('[data-preview-receipt-details]');
    if (receiptDetails) receiptDetails.hidden = true;
    const selectedBody = resultRegion.querySelector('[data-preview-selected-body]');
    if (selectedBody) selectedBody.replaceChildren();
    const omittedBody = resultRegion.querySelector('[data-preview-omitted-body]');
    if (omittedBody) omittedBody.replaceChildren();
    const metaEl = resultRegion.querySelector('[data-preview-meta]');
    if (metaEl) metaEl.replaceChildren();
  }

  function resetFormInputs(root, config) {
    const queryEl = root.querySelector('[data-preview-query]');
    if (queryEl) queryEl.value = '';
    const budgetEl = root.querySelector('[data-preview-budget]');
    if (budgetEl) budgetEl.value = String(config.default_bytes);
    root.querySelectorAll('[data-preview-family]').forEach(checkbox => {
      checkbox.checked = checkbox.value === 'memory';
    });
  }

  function setBusy(root, busy, config) {
    const submit = root.querySelector('[data-preview-submit]');
    const label = root.querySelector('[data-preview-submit-label]');
    const spinner = root.querySelector('[data-preview-spinner]');
    if (submit) submit.disabled = busy;
    if (label) label.textContent = busy ? config.labels.preview_submitting : config.labels.preview_submit;
    if (spinner) spinner.hidden = !busy;
    if (busy) {
      root.setAttribute('aria-busy', 'true');
    } else {
      root.removeAttribute('aria-busy');
    }
  }

  function renderSelectedRows(tbody, items, config) {
    const {labels} = config;
    tbody.replaceChildren();
    if (!items || items.length === 0) {
      const row = el('tr');
      const cell = el('td', 'text-secondary', labels.preview_selected_empty);
      cell.colSpan = 4;
      row.append(cell);
      tbody.append(row);
      return;
    }

    for (const item of items) {
      const row = el('tr');
      row.dataset.selectedKind = item.kind;

      // Source column: family label + exact receipt family + scope if cross-scope + identifier
      const sourceCell = el('td', 'context-preview-reference');
      const familyBadge = el('span', 'badge bg-blue-lt me-1', familyLabel(item.kind, labels));
      sourceCell.append(familyBadge);
      sourceCell.append(el('code', 'small', item.kind));
      if (item.source_type === 'artifact') {
        const idWrap = el('div', 'mt-1');
        if (typeof item.url === 'string' && item.url.startsWith('/dashboard/')) {
          const link = el('a', '', item.artifact_id);
          link.href = item.url;
          link.setAttribute('hx-boost', 'false');
          idWrap.append(link);
        } else {
          idWrap.append(el('span', '', item.artifact_id));
        }
        sourceCell.append(idWrap);
        if (item.scope_id && item.scope_id !== config.scope_id) {
          sourceCell.append(el('div', 'small text-secondary', `${labels.preview_scope_prefix}: ${item.scope_id}`));
        }
      }
      row.append(sourceCell);

      // Exact revision column
      const revCell = el('td');
      if (item.source_type === 'artifact') {
        const revBadge = el('code', '', `@${item.revision}`);
        revBadge.dataset.selectedRevision = String(item.revision);
        revCell.append(revBadge);
      } else {
        revCell.textContent = labels.unknown_value;
      }
      row.append(revCell);

      // Rendered bytes column
      row.append(el('td', '', `${item.rendered_bytes} B`));

      // Truncation column
      const truncCell = el('td');
      const truncBadge = el(
        'span',
        'badge ' + (item.truncated ? 'bg-yellow-lt' : 'bg-green-lt'),
        item.truncated ? labels.context_truncated : labels.context_full,
      );
      truncBadge.dataset.selectedTruncated = item.truncated ? 'true' : 'false';
      truncCell.append(truncBadge);
      row.append(truncCell);

      tbody.append(row);
    }
  }

  function renderOmittedRows(tbody, groups, config) {
    const {labels} = config;
    tbody.replaceChildren();
    if (!groups || groups.length === 0) {
      const row = el('tr');
      const cell = el('td', 'text-secondary', labels.preview_omitted_empty);
      cell.colSpan = 3;
      row.append(cell);
      tbody.append(row);
      return;
    }

    for (const group of groups) {
      const row = el('tr');
      row.dataset.omissionFamily = group.family;
      row.dataset.omissionReason = group.reason;

      const familyCell = el('td');
      familyCell.append(el('span', 'me-1', familyLabel(group.family, labels)));
      familyCell.append(el('code', 'small', group.family));
      row.append(familyCell);

      const reasonCell = el('td');
      reasonCell.append(el('span', 'me-1', omissionReasonLabel(group.reason, labels)));
      reasonCell.append(el('code', 'small', group.reason));
      row.append(reasonCell);

      const countCell = el('td');
      countCell.append(el('span', '', String(group.count)));
      if (group.reason === 'not_retrieved') {
        countCell.append(el('span', 'small text-secondary ms-1', `(${labels.preview_not_retrieved_marker})`));
      }
      row.append(countCell);

      tbody.append(row);
    }
  }

  function renderEmptyExplanation(container, data, config) {
    const {labels} = config;
    if (data.status !== 'empty') {
      container.hidden = true;
      container.replaceChildren();
      delete container.dataset.emptyKind;
      return;
    }
    const explanation = data.empty_explanation || {kind: 'unknown', reasons: []};
    container.dataset.emptyKind = explanation.kind;
    container.className = 'alert mb-3 ' + (explanation.kind === 'budget_omitted' ? 'alert-warning' : 'alert-info');
    container.replaceChildren();

    let message = labels.preview_empty_unknown;
    if (explanation.kind === 'budget_omitted') {
      message = formatTemplate(labels.preview_empty_budget_omitted, {
        reasons: formatOmissionList(explanation.reasons || [], labels),
      });
    } else if (explanation.kind === 'candidates_omitted') {
      message = formatTemplate(labels.preview_empty_candidates_omitted, {
        reasons: formatOmissionList(explanation.reasons || [], labels),
      });
    } else if (explanation.kind === 'no_matches') {
      message = labels.preview_empty_no_matches;
    } else if (data.receipt_status === 'unavailable') {
      message = labels.preview_empty_unknown_no_receipt;
    }

    container.append(el('p', 'mb-0', message));
    container.hidden = false;
  }

  function renderResult(root, state, data, config, signature) {
    const State = window.PowerContextPreviewState;
    const {labels} = config;
    const resultRegion = root.querySelector('[data-preview-result]');
    if (!resultRegion) return;

    state.lastSignature = signature;
    state.rawContent = data.status === 'ready' ? data.content : null;

    const actualUtf8Bytes = data.status === 'ready' ? State.utf8ByteLength(data.content) : 0;
    const budgetBytes = data.requested_max_bytes;

    // Summary metrics
    const statusEl = resultRegion.querySelector('[data-preview-status]');
    if (statusEl) {
      statusEl.replaceChildren(
        el(
          'span',
          'badge ' + (data.status === 'ready' ? 'bg-green-lt' : 'bg-secondary-lt'),
          data.status === 'ready' ? labels.preview_status_ready : labels.preview_status_empty,
        ),
      );
      statusEl.dataset.resultStatus = data.status;
    }

    const bytesEl = resultRegion.querySelector('[data-preview-bytes]');
    if (bytesEl) {
      bytesEl.textContent = formatTemplate(labels.preview_bytes_of_budget, {
        actual: actualUtf8Bytes,
        budget: budgetBytes,
      });
      bytesEl.dataset.actualBytes = String(actualUtf8Bytes);
      bytesEl.dataset.budgetBytes = String(budgetBytes);
    }

    const receiptStatusEl = resultRegion.querySelector('[data-preview-receipt-status]');
    if (receiptStatusEl) {
      const receiptText =
        data.receipt_status === 'available'
          ? labels.preview_receipt_available
          : data.receipt_status === 'invalid'
            ? labels.preview_receipt_invalid
            : labels.preview_receipt_unavailable;
      const receiptBadgeClass = data.receipt_status === 'available' ? 'bg-green-lt' : 'bg-yellow-lt';
      receiptStatusEl.replaceChildren(el('span', `badge ${receiptBadgeClass}`, receiptText));
      receiptStatusEl.dataset.receiptStatus = data.receipt_status;
    }

    const selectedCountEl = resultRegion.querySelector('[data-preview-selected-count]');
    if (selectedCountEl) {
      selectedCountEl.textContent =
        data.receipt_status === 'available' && data.receipt ? String(data.receipt.selected.length) : labels.unknown_value;
    }

    // Empty explanation
    const emptyBox = resultRegion.querySelector('[data-preview-empty-explanation]');
    if (emptyBox) renderEmptyExplanation(emptyBox, data, config);

    // Original text card (verbatim text, exact UTF-8 byte badge, copy button)
    const textCard = resultRegion.querySelector('[data-preview-text-card]');
    const pre = resultRegion.querySelector('[data-preview-content]');
    const textBytesBadge = resultRegion.querySelector('[data-preview-text-bytes]');
    const copyStatus = resultRegion.querySelector('[data-preview-copy-status]');
    if (copyStatus) copyStatus.textContent = '';
    if (textCard && pre) {
      if (data.status === 'ready') {
        pre.textContent = data.content;
        if (textBytesBadge) {
          textBytesBadge.textContent = formatTemplate(labels.preview_bytes_exact, {actual: actualUtf8Bytes});
        }
        textCard.hidden = false;
      } else {
        pre.textContent = '';
        if (textBytesBadge) textBytesBadge.textContent = '';
        textCard.hidden = true;
      }
    }

    // Receipt availability notice vs receipt tables
    const receiptNotice = resultRegion.querySelector('[data-preview-receipt-notice]');
    const receiptDetails = resultRegion.querySelector('[data-preview-receipt-details]');
    if (data.receipt_status === 'available' && data.receipt) {
      if (receiptNotice) {
        receiptNotice.hidden = true;
        receiptNotice.textContent = '';
      }
      if (receiptDetails) receiptDetails.hidden = false;
      const selectedBody = resultRegion.querySelector('[data-preview-selected-body]');
      const omittedBody = resultRegion.querySelector('[data-preview-omitted-body]');
      if (selectedBody) renderSelectedRows(selectedBody, data.receipt.selected, config);
      if (omittedBody) renderOmittedRows(omittedBody, data.receipt.omitted, config);
    } else {
      if (receiptDetails) receiptDetails.hidden = true;
      const selectedBody = resultRegion.querySelector('[data-preview-selected-body]');
      const omittedBody = resultRegion.querySelector('[data-preview-omitted-body]');
      if (selectedBody) selectedBody.replaceChildren();
      if (omittedBody) omittedBody.replaceChildren();
      if (receiptNotice) {
        receiptNotice.textContent =
          data.receipt_status === 'invalid'
            ? labels.preview_receipt_invalid_notice
            : labels.preview_receipt_unavailable_notice;
        receiptNotice.hidden = false;
      }
    }

    // Footer metadata (Receipt ID / Request ID)
    const metaEl = resultRegion.querySelector('[data-preview-meta]');
    if (metaEl) {
      metaEl.replaceChildren();
      if (data.receipt && data.receipt.receipt_id) {
        const span = el('span');
        span.append(document.createTextNode(`${labels.preview_receipt_id}: `));
        span.append(el('code', '', data.receipt.receipt_id));
        metaEl.append(span);
      }
      if (data.request_id) {
        const span = el('span');
        span.append(document.createTextNode(`${labels.context_request_id}: `));
        span.append(el('code', '', data.request_id));
        metaEl.append(span);
      }
    }

    const staleBanner = root.querySelector('[data-preview-stale]');
    if (staleBanner) staleBanner.hidden = true;
    resultRegion.classList.remove('is-stale');
    resultRegion.hidden = false;
  }

  function resetWorkspace(root, state, {clearInputs = false} = {}) {
    state.guard.invalidate();
    setBusy(root, false, state.config);
    clearFieldErrors(root);
    clearErrorBanner(root);
    clearResult(root, state);
    if (clearInputs) {
      resetFormInputs(root, state.config);
    }
  }

  function handleInputMutation(root, state) {
    const State = window.PowerContextPreviewState;
    clearFieldErrors(root);
    clearErrorBanner(root);
    if (state.guard.isInFlight()) {
      state.guard.invalidate();
      setBusy(root, false, state.config);
    }
    if (state.lastSignature !== null) {
      const currentSig = State.snapshotSignature(readInputs(root, state.config));
      const stale = currentSig !== state.lastSignature;
      const staleBanner = root.querySelector('[data-preview-stale]');
      const resultRegion = root.querySelector('[data-preview-result]');
      if (staleBanner) staleBanner.hidden = !stale;
      if (resultRegion) resultRegion.classList.toggle('is-stale', stale);
    }
  }

  async function handleSubmit(root, state, event) {
    event.preventDefault();
    const State = window.PowerContextPreviewState;
    if (state.guard.isInFlight()) return;

    const inputs = readInputs(root, state.config);
    const validation = State.validateInputs(inputs, {
      minBytes: state.config.min_bytes,
      maxBytes: state.config.max_bytes,
      maxQueryLength: state.config.max_query_length,
    });
    if (!validation.ok) {
      showFieldErrors(root, validation.errors, state.config.labels);
      return;
    }

    clearFieldErrors(root);
    clearErrorBanner(root);

    const requestHandle = state.guard.begin();
    if (!requestHandle) return;
    const {token, signal} = requestHandle;
    const signature = State.snapshotSignature(inputs);
    setBusy(root, true, state.config);

    const timeoutController = new AbortController();
    const onAbort = () => timeoutController.abort();
    signal.addEventListener('abort', onAbort, {once: true});
    const timer = setTimeout(() => timeoutController.abort(), REQUEST_TIMEOUT_MS);

    let outcome;
    try {
      const response = await fetch(state.config.run_url, {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(validation.payload),
        signal: timeoutController.signal,
      });
      let body = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      outcome = State.classifyHttpOutcome({
        status: response.status,
        body,
        networkError: false,
        aborted: signal.aborted,
      });
    } catch {
      outcome = State.classifyHttpOutcome({
        status: 0,
        body: null,
        networkError: !signal.aborted,
        aborted: signal.aborted,
      });
    } finally {
      clearTimeout(timer);
      signal.removeEventListener('abort', onAbort);
    }

    if (!root.isConnected || !state.guard.isCurrent(token)) return;
    state.guard.finish(token);
    setBusy(root, false, state.config);

    if (outcome.kind === 'aborted') return;
    if (outcome.kind === 'validation') {
      showFieldErrors(root, outcome.fields, state.config.labels);
      return;
    }
    if (outcome.kind !== 'success') {
      clearResult(root, state);
      showErrorBanner(root, outcome, state.config);
      return;
    }
    if (outcome.data.scope_id !== state.config.scope_id) {
      return;
    }
    renderResult(root, state, outcome.data, state.config, signature);
  }

  function mountRoot(root) {
    if (instances.has(root)) return;
    const config = readConfig(root);
    const State = window.PowerContextPreviewState;
    if (!config || !State) return;

    const state = {
      config,
      guard: State.createRequestGuard(),
      lastSignature: null,
      rawContent: null,
    };
    instances.set(root, state);

    // Ensure clean initial state on mount (including Back/Forward history restores).
    resetWorkspace(root, state, {clearInputs: true});

    const form = root.querySelector('[data-context-preview-form]');
    if (form) {
      form.addEventListener('submit', event => {
        void handleSubmit(root, state, event);
      });
      form.addEventListener('input', () => handleInputMutation(root, state));
      form.addEventListener('change', () => handleInputMutation(root, state));
    }

    root.querySelectorAll('[data-budget-preset]').forEach(button => {
      button.addEventListener('click', () => {
        const budgetEl = root.querySelector('[data-preview-budget]');
        if (!budgetEl) return;
        budgetEl.value = button.dataset.budgetPreset || String(config.default_bytes);
        handleInputMutation(root, state);
      });
    });

    const resetBtn = root.querySelector('[data-preview-reset]');
    if (resetBtn) {
      resetBtn.addEventListener('click', () => {
        resetWorkspace(root, state, {clearInputs: true});
      });
    }

    const copyBtn = root.querySelector('[data-preview-copy]');
    if (copyBtn) {
      copyBtn.addEventListener('click', async () => {
        if (typeof state.rawContent !== 'string') return;
        const ok = await copyExactText(state.rawContent);
        const statusEl = root.querySelector('[data-preview-copy-status]');
        if (statusEl) {
          statusEl.textContent = ok ? config.labels.preview_copy_success : config.labels.preview_copy_failed;
        }
      });
    }
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        state.guard.invalidate();
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-context-preview]').forEach(mountRoot);
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    let navigating = event.detail.target?.id === 'workspace';
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const nextScope = url.searchParams.get('scope');
      const scopeChanged = url.searchParams.has('scope') && nextScope !== state.config.scope_id;
      if (url.pathname !== location.pathname || scopeChanged) {
        navigating = true;
        resetWorkspace(root, state, {clearInputs: true});
      }
    }
    if (navigating && activeHistoryXhr && event.detail.xhr !== activeHistoryXhr) {
      abortActiveHistoryXhr();
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.guard.invalidate();
      instances.delete(root);
    }
  });

  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) {
      resetWorkspace(root, state, {clearInputs: true});
    }
  });

  document.addEventListener('htmx:historyCacheMiss', event => {
    for (const [root, state] of instances) {
      resetWorkspace(root, state, {clearInputs: true});
    }
    const nextXhr = event.detail?.xhr || null;
    if (activeHistoryXhr && activeHistoryXhr !== nextXhr) {
      abortActiveHistoryXhr();
    }
    activeHistoryXhr = nextXhr;
    if (nextXhr) {
      nextXhr.addEventListener(
        'loadend',
        () => {
          if (activeHistoryXhr === nextXhr) {
            activeHistoryXhr = null;
          }
        },
        {once: true},
      );
    }
  });

  document.addEventListener('htmx:historyCacheMissLoad', event => {
    if (event.detail?.xhr === activeHistoryXhr) {
      activeHistoryXhr = null;
    }
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const xhr = event.detail?.xhr;
    if (!xhr || xhr !== activeHistoryXhr) return;
    activeHistoryXhr = null;
    for (const [root, state] of instances) {
      resetWorkspace(root, state, {clearInputs: true});
    }
    if (xhr.status === 401 || xhr.status === 403 || xhr.getResponseHeader('X-Dashboard-HTML') === '1') {
      window.location.replace(location.href);
    }
  });

  window.addEventListener('popstate', () => {
    for (const [root, state] of instances) {
      resetWorkspace(root, state, {clearInputs: true});
    }
  });

  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) {
      resetWorkspace(root, state, {clearInputs: true});
    }
  });

  document.addEventListener('dashboard:session-expired', () => {
    for (const [root, state] of instances) {
      state.guard.invalidate();
      if (!root.isConnected) {
        instances.delete(root);
        continue;
      }
      setBusy(root, false, state.config);
      clearFieldErrors(root);
      clearResult(root, state);
      showErrorBanner(root, {kind: 'denied', status: 401, requestId: null}, state.config);
    }
  });

  document.addEventListener('htmx:afterSwap', mount);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
