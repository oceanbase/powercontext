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
  const encoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

  function utf8ByteLength(text) {
    if (typeof text !== 'string' || !text.length) return 0;
    if (encoder) return encoder.encode(text).length;
    return unescape(encodeURIComponent(text)).length;
  }

  function formatNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString('en-US') : String(value);
  }

  function parseIntegerBudget(raw) {
    const text = String(raw ?? '').trim();
    if (!text) return {ok: false, reason: 'invalid'};
    if (!/^[+-]?\d+$/.test(text)) return {ok: false, reason: 'invalid'};
    const parsed = Number.parseInt(text, 10);
    if (!Number.isSafeInteger(parsed)) return {ok: false, reason: 'invalid'};
    return {ok: true, value: parsed};
  }

  function formatFamilyLimitError(config) {
    const cap = config.maxEntries;
    if (cap === 1 && config.labels.validationFamiliesLimitOne) {
      return config.labels.validationFamiliesLimitOne;
    }
    const template = config.labels.validationFamiliesLimit || config.labels.validationFamiliesEmpty;
    return template.replaceAll('{count}', formatNumber(cap));
  }

  function validateInputs(inputs, config) {
    const errors = {};
    const query = String(inputs.query ?? '');
    if (!query.trim()) {
      errors.query = config.labels.validationQueryBlank;
    } else if (query.length > config.maxQueryChars) {
      errors.query = config.labels.validationQueryTooLong;
    }

    const families = Array.isArray(inputs.families) ? inputs.families : [];
    if (!families.length) {
      errors.families = config.labels.validationFamiliesEmpty;
    } else if (typeof config.maxEntries === 'number' && families.length > config.maxEntries) {
      errors.families = formatFamilyLimitError(config);
    }

    const budget = parseIntegerBudget(inputs.maxBytes);
    if (!budget.ok) {
      errors.max_bytes = config.labels.validationBudgetInvalid;
    } else if (budget.value < config.minBudget || budget.value > config.maxBudget) {
      errors.max_bytes = config.labels.validationBudgetRange;
    }

    return {
      valid: Object.keys(errors).length === 0,
      errors,
      payload: Object.keys(errors).length === 0 ? {
        scope_id: config.scope,
        query,
        families,
        max_bytes: budget.value,
      } : null,
    };
  }

  function createController(root) {
    const configEl = root.querySelector('[data-preview-config]');
    if (!configEl) return null;
    const config = JSON.parse(configEl.textContent);
    const form = root.querySelector('[data-preview-form]');
    const queryInput = root.querySelector('#preview-query');
    const budgetInput = root.querySelector('#preview-budget');
    const familyInputs = Array.from(root.querySelectorAll('input[name="families"]'));
    const submitBtn = root.querySelector('[data-preview-submit]');
    const spinner = root.querySelector('[data-preview-spinner]');
    const submitLabel = root.querySelector('[data-preview-submit-label]');
    const statusText = root.querySelector('[data-preview-status-text]');
    const results = root.querySelector('[data-preview-results]');
    const staleBanner = root.querySelector('[data-preview-stale]');
    const errorBox = root.querySelector('[data-preview-error]');
    const errorTitle = root.querySelector('[data-preview-error-title]');
    const errorBody = root.querySelector('[data-preview-error-body]');
    const errorAction = root.querySelector('[data-preview-error-action]');
    const errorRequestId = root.querySelector('[data-preview-error-request-id]');
    const summaryCard = root.querySelector('[data-preview-summary]');
    const resultStatusEl = root.querySelector('[data-preview-result-status]');
    const bytesSummaryEl = root.querySelector('[data-preview-bytes-summary]');
    const selectedCountEl = root.querySelector('[data-preview-selected-count]');
    const receiptStatusEl = root.querySelector('[data-preview-receipt-status]');
    const emptyExplanation = root.querySelector('[data-preview-empty-explanation]');
    const textCard = root.querySelector('[data-preview-text-card]');
    const contentPre = root.querySelector('[data-preview-content]');
    const copyBtn = root.querySelector('[data-preview-copy]');
    const copyStatus = root.querySelector('[data-preview-copy-status]');
    const receiptNotice = root.querySelector('[data-preview-receipt-notice]');
    const selectedCard = root.querySelector('[data-preview-selected-card]');
    const selectedBody = root.querySelector('[data-preview-selected-body]');
    const omittedCard = root.querySelector('[data-preview-omitted-card]');
    const omittedBody = root.querySelector('[data-preview-omitted-body]');
    const boundaryEl = root.querySelector('[data-preview-boundary]');

    const state = {
      seq: 0,
      controller: null,
      inFlight: false,
      hasResult: false,
      exactContent: null,
      scope: config.scope,
      copyTimer: null,
    };

    function setFieldError(field, message) {
      const errorEl = root.querySelector(`[data-error-for="${field}"]`);
      if (!errorEl) return;
      const hasError = Boolean(message);
      errorEl.textContent = message || '';
      errorEl.hidden = !hasError;
      errorEl.classList.toggle('d-block', hasError);
      if (field === 'families') {
        const fieldset = root.querySelector('#preview-families');
        if (fieldset) fieldset.setAttribute('aria-invalid', hasError ? 'true' : 'false');
        return;
      }
      const input = field === 'query' ? queryInput : budgetInput;
      if (input) {
        input.classList.toggle('is-invalid', hasError);
        input.setAttribute('aria-invalid', hasError ? 'true' : 'false');
      }
    }

    function clearValidationErrors() {
      setFieldError('query', '');
      setFieldError('families', '');
      setFieldError('max_bytes', '');
    }

    function setBusy(busy) {
      state.inFlight = busy;
      submitBtn.disabled = busy;
      spinner.hidden = !busy;
      submitLabel.textContent = busy ? config.labels.running : config.labels.submit;
      statusText.textContent = busy ? config.labels.running : '';
      if (busy) root.setAttribute('aria-busy', 'true');
      else root.removeAttribute('aria-busy');
    }

    function clearResults() {
      state.hasResult = false;
      state.exactContent = null;
      clearTimeout(state.copyTimer);
      copyStatus.textContent = '';
      results.hidden = true;
      results.classList.remove('is-stale');
      staleBanner.hidden = true;
      errorBox.hidden = true;
      errorBox.className = 'alert mb-3';
      errorAction.hidden = true;
      errorRequestId.hidden = true;
      summaryCard.hidden = true;
      emptyExplanation.hidden = true;
      emptyExplanation.textContent = '';
      textCard.hidden = true;
      contentPre.textContent = '';
      receiptNotice.hidden = true;
      receiptNotice.textContent = '';
      selectedCard.hidden = true;
      selectedBody.replaceChildren();
      omittedCard.hidden = true;
      omittedBody.replaceChildren();
      boundaryEl.hidden = true;
    }

    function resetAll() {
      state.seq += 1;
      state.controller?.abort();
      state.controller = null;
      setBusy(false);
      clearValidationErrors();
      queryInput.value = '';
      budgetInput.value = String(config.defaultBudget);
      const defaults = new Set(config.defaultFamilies);
      for (const checkbox of familyInputs) {
        checkbox.checked = defaults.has(checkbox.value);
      }
      clearResults();
    }

    function markStaleOnEdit() {
      // Editing inputs supersedes any in-flight request so late responses cannot overwrite the view.
      state.seq += 1;
      if (state.controller) {
        state.controller.abort();
        state.controller = null;
      }
      if (state.inFlight) {
        setBusy(false);
      }
      if (state.hasResult) {
        staleBanner.hidden = false;
        results.classList.add('is-stale');
      } else if (!errorBox.hidden) {
        clearResults();
      }
    }

    function familyLabel(family) {
      return config.labels.families[family] || family;
    }

    function omissionLabel(reason) {
      return config.labels.omissions[reason] || reason;
    }

    function renderError(kind, requestId) {
      clearResults();
      results.hidden = false;
      errorBox.hidden = false;
      errorBox.dataset.errorKind = kind;
      const styles = {
        unauthorized: 'alert alert-warning mb-3',
        forbidden: 'alert alert-danger mb-3',
        not_found: 'alert alert-warning mb-3',
        invalid_request: 'alert alert-warning mb-3',
        service_error: 'alert alert-danger mb-3',
      };
      errorBox.className = styles[kind] || 'alert alert-danger mb-3';
      const titles = {
        unauthorized: config.labels.errorUnauthorizedTitle,
        forbidden: config.labels.errorForbiddenTitle,
        not_found: config.labels.errorNotFoundTitle,
        invalid_request: config.labels.errorInvalidTitle,
        service_error: config.labels.errorServiceTitle,
      };
      const bodies = {
        unauthorized: config.labels.errorUnauthorizedBody,
        forbidden: config.labels.errorForbiddenBody,
        not_found: config.labels.errorNotFoundBody,
        invalid_request: config.labels.errorInvalidBody,
        service_error: config.labels.errorServiceBody,
      };
      errorTitle.textContent = titles[kind] || config.labels.errorServiceTitle;
      errorBody.textContent = bodies[kind] || config.labels.errorServiceBody;
      errorAction.hidden = kind !== 'unauthorized';
      if (requestId) {
        errorRequestId.textContent = `${config.labels.requestId}: ${requestId}`;
        errorRequestId.hidden = false;
      }
    }

    function renderEmptyExplanation(data) {
      if (data.status !== 'empty') return;
      const info = data.empty_reason || {kind: 'unknown', reasons: []};
      emptyExplanation.dataset.emptyKind = info.kind;
      if (info.kind === 'budget_omission') {
        const reasonLabels = (info.reasons || []).map(reason => `${omissionLabel(reason)} (${reason})`).join(', ');
        emptyExplanation.textContent = config.labels.emptyBudget.replace('{reasons}', reasonLabels);
      } else if (info.kind === 'no_matches') {
        emptyExplanation.textContent = config.labels.emptyNoMatches;
      } else {
        emptyExplanation.textContent = config.labels.emptyUnknown;
      }
      emptyExplanation.hidden = false;
    }

    function renderSelectedItems(receipt) {
      selectedBody.replaceChildren();
      if (!receipt.selected.length) {
        const row = document.createElement('tr');
        const cell = document.createElement('td');
        cell.colSpan = 4;
        cell.className = 'text-secondary';
        cell.textContent = config.labels.noSelected;
        row.appendChild(cell);
        selectedBody.appendChild(row);
        selectedCard.hidden = false;
        return;
      }

      for (const item of receipt.selected) {
        const row = document.createElement('tr');
        row.dataset.selectedItem = item.kind;

        const sourceCell = document.createElement('td');
        const familyDiv = document.createElement('div');
        familyDiv.className = 'fw-medium';
        familyDiv.textContent = familyLabel(item.kind);
        sourceCell.appendChild(familyDiv);
        if (item.scope_id) {
          const scopeDiv = document.createElement('div');
          scopeDiv.className = 'small text-secondary context-reference';
          scopeDiv.textContent = item.scope_id;
          sourceCell.appendChild(scopeDiv);
        }
        row.appendChild(sourceCell);

        const revisionCell = document.createElement('td');
        revisionCell.className = 'context-reference';
        revisionCell.dataset.selectedRevision = '';
        if (item.kind === 'code') {
          revisionCell.textContent = `${item.path}:${item.start_line}-${item.end_line}`;
        } else {
          const revText = `${item.artifact_id} @${item.revision}`;
          if (item.url) {
            const link = document.createElement('a');
            link.href = item.url;
            link.textContent = revText;
            revisionCell.appendChild(link);
          } else {
            revisionCell.textContent = revText;
          }
        }
        row.appendChild(revisionCell);

        const bytesCell = document.createElement('td');
        bytesCell.textContent = `${formatNumber(item.rendered_bytes)} B`;
        row.appendChild(bytesCell);

        const truncCell = document.createElement('td');
        const badge = document.createElement('span');
        badge.className = item.truncated ? 'badge bg-yellow-lt' : 'badge bg-green-lt';
        badge.dataset.truncationStatus = item.truncated ? 'truncated' : 'complete';
        badge.textContent = item.truncated ? config.labels.truncated : config.labels.full;
        truncCell.appendChild(badge);
        row.appendChild(truncCell);

        selectedBody.appendChild(row);
      }
      selectedCard.hidden = false;
    }

    function renderOmissions(receipt) {
      omittedBody.replaceChildren();
      if (!receipt.omitted.length) {
        const row = document.createElement('tr');
        const cell = document.createElement('td');
        cell.colSpan = 3;
        cell.className = 'text-secondary';
        cell.textContent = config.labels.noOmissions;
        row.appendChild(cell);
        omittedBody.appendChild(row);
        omittedCard.hidden = false;
        return;
      }

      for (const group of receipt.omitted) {
        const row = document.createElement('tr');
        row.dataset.omissionReason = group.reason;

        const familyCell = document.createElement('td');
        familyCell.textContent = familyLabel(group.family);
        row.appendChild(familyCell);

        const reasonCell = document.createElement('td');
        reasonCell.textContent = `${omissionLabel(group.reason)} (${group.reason})`;
        row.appendChild(reasonCell);

        const countCell = document.createElement('td');
        countCell.dataset.omissionCount = String(group.count);
        countCell.textContent = formatNumber(group.count);
        row.appendChild(countCell);

        omittedBody.appendChild(row);
      }
      omittedCard.hidden = false;
    }

    function renderSuccess(data) {
      clearResults();
      state.hasResult = true;
      state.exactContent = typeof data.content === 'string' ? data.content : null;

      results.hidden = false;
      summaryCard.hidden = false;
      resultStatusEl.textContent = data.status === 'ready' ? config.labels.ready : config.labels.empty;
      resultStatusEl.dataset.resultStatus = data.status;

      const actualBytes = state.exactContent === null ? 0 : utf8ByteLength(state.exactContent);
      bytesSummaryEl.dataset.actualBytes = String(actualBytes);
      bytesSummaryEl.dataset.budgetBytes = String(data.budget_bytes);
      bytesSummaryEl.textContent = `${formatNumber(actualBytes)} / ${formatNumber(data.budget_bytes)} B`;

      const receipt = data.receipt_state === 'available' ? data.receipt : null;
      selectedCountEl.textContent = receipt ? formatNumber(receipt.selected.length) : config.labels.unknownValue;

      if (receipt) {
        receiptStatusEl.textContent = `${config.labels.receiptAvailable} · ${receipt.receipt_id}`;
      } else if (data.receipt_state === 'invalid') {
        receiptStatusEl.textContent = config.labels.receiptInvalid;
      } else {
        receiptStatusEl.textContent = config.labels.receiptMissing;
      }

      renderEmptyExplanation(data);

      if (state.exactContent !== null && state.exactContent.length > 0) {
        contentPre.textContent = state.exactContent;
        copyBtn.disabled = false;
        textCard.hidden = false;
      }

      if (receipt) {
        renderSelectedItems(receipt);
        renderOmissions(receipt);
      } else {
        receiptNotice.textContent = data.receipt_state === 'invalid'
          ? config.labels.invalidReceiptNotice
          : config.labels.noReceiptNotice;
        receiptNotice.hidden = false;
      }

      boundaryEl.hidden = false;
    }

    async function copyExactText() {
      if (typeof state.exactContent !== 'string') return;
      clearTimeout(state.copyTimer);
      try {
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          await navigator.clipboard.writeText(state.exactContent);
        } else {
          const area = document.createElement('textarea');
          area.value = state.exactContent;
          area.setAttribute('readonly', '');
          area.style.position = 'fixed';
          area.style.opacity = '0';
          document.body.appendChild(area);
          area.select();
          const copied = document.execCommand('copy');
          area.remove();
          if (!copied) throw new Error('copy_failed');
        }
        copyStatus.textContent = config.labels.copied;
      } catch {
        copyStatus.textContent = config.labels.copyFailed;
      }
      state.copyTimer = setTimeout(() => {
        if (root.isConnected) copyStatus.textContent = '';
      }, 2500);
    }

    async function submitPreview(event) {
      event.preventDefault();
      if (state.inFlight) return;
      clearValidationErrors();

      const checkedFamilies = familyInputs.filter(item => item.checked).map(item => item.value);
      const checked = validateInputs({
        query: queryInput.value,
        families: checkedFamilies,
        maxBytes: budgetInput.value,
      }, config);

      if (!checked.valid) {
        for (const [field, message] of Object.entries(checked.errors)) {
          setFieldError(field, message);
        }
        return;
      }

      state.seq += 1;
      const seq = state.seq;
      const expectedScope = state.scope;
      state.controller?.abort();
      const controller = new AbortController();
      state.controller = controller;
      setBusy(true);

      try {
        const response = await fetch(root.dataset.runUrl, {
          method: 'POST',
          credentials: 'same-origin',
          cache: 'no-store',
          headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
          body: JSON.stringify(checked.payload),
          signal: controller.signal,
        });
        if (seq !== state.seq || !root.isConnected || state.scope !== expectedScope) return;

        if (response.status === 401) {
          renderError('unauthorized', null);
          return;
        }

        let data = null;
        try {
          data = await response.json();
        } catch {
          data = null;
        }
        if (seq !== state.seq || !root.isConnected || state.scope !== expectedScope) return;

        const requestId = data?.error?.request_id || data?.request_id || null;
        if (response.status === 403) {
          renderError('forbidden', requestId);
          return;
        }
        if (response.status === 404) {
          renderError('not_found', requestId);
          return;
        }
        if (response.status === 422) {
          const fields = data?.error?.fields;
          if (fields && typeof fields === 'object') {
            if (fields.query === 'blank') setFieldError('query', config.labels.validationQueryBlank);
            else if (fields.query === 'too_long') setFieldError('query', config.labels.validationQueryTooLong);
            if (fields.families === 'too_many') setFieldError('families', formatFamilyLimitError(config));
            else if (fields.families) setFieldError('families', config.labels.validationFamiliesEmpty);
            if (fields.max_bytes === 'out_of_range') setFieldError('max_bytes', config.labels.validationBudgetRange);
            else if (fields.max_bytes) setFieldError('max_bytes', config.labels.validationBudgetInvalid);
          } else {
            renderError('invalid_request', requestId);
          }
          return;
        }
        if (!response.ok || !data || !['ready', 'empty'].includes(data.status)) {
          renderError('service_error', requestId);
          return;
        }
        if (data.scope_id && data.scope_id !== expectedScope) return;
        renderSuccess(data);
      } catch (error) {
        if (error?.name === 'AbortError') return;
        if (seq !== state.seq || !root.isConnected || state.scope !== expectedScope) return;
        renderError('service_error', null);
      } finally {
        if (seq === state.seq && state.controller === controller) {
          state.controller = null;
          setBusy(false);
        }
      }
    }

    form.addEventListener('submit', submitPreview);
    queryInput.addEventListener('input', () => {
      setFieldError('query', '');
      markStaleOnEdit();
    });
    budgetInput.addEventListener('input', () => {
      setFieldError('max_bytes', '');
      markStaleOnEdit();
    });
    for (const checkbox of familyInputs) {
      checkbox.addEventListener('change', () => {
        const checkedCount = familyInputs.filter(item => item.checked).length;
        if (typeof config.maxEntries === 'number' && checkedCount > config.maxEntries) {
          setFieldError('families', formatFamilyLimitError(config));
        } else {
          setFieldError('families', '');
        }
        markStaleOnEdit();
      });
    }
    for (const presetBtn of root.querySelectorAll('[data-budget-preset]')) {
      presetBtn.addEventListener('click', () => {
        budgetInput.value = presetBtn.dataset.budgetPreset;
        setFieldError('max_bytes', '');
        markStaleOnEdit();
      });
    }
    copyBtn.addEventListener('click', () => {
      void copyExactText();
    });

    return {
      state,
      resetAll,
      destroy() {
        state.seq += 1;
        state.controller?.abort();
        state.controller = null;
        clearTimeout(state.copyTimer);
      },
    };
  }

  function mount() {
    for (const [root, instance] of instances) {
      if (!root.isConnected) {
        instance.destroy();
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-context-preview]').forEach(root => {
      if (instances.has(root)) return;
      const instance = createController(root);
      if (instance) instances.set(root, instance);
    });
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, instance] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const nextScope = url.searchParams.get('scope');
      const scopeChanged = url.searchParams.has('scope') && nextScope !== root.dataset.scope;
      if (url.pathname !== location.pathname || scopeChanged) {
        instance.resetAll();
      }
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, instance] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      instance.destroy();
      instances.delete(root);
    }
  });

  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [, instance] of instances) {
      instance.resetAll();
    }
  });

  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);

  if (typeof globalThis !== 'undefined') {
    globalThis.__powercontextContextPreview = {
      utf8ByteLength,
      parseIntegerBudget,
      validateInputs,
      mount,
    };
  }
})();
