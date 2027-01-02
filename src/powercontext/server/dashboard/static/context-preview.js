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
  const format = (text, fields) => text.replace(/\{(\w+)\}/g, (match, key) => fields[key] ?? match);
  const withCurrentPreferences = params => {
    const current = new URLSearchParams(location.search);
    const period = current.get('period');
    if (period) params.set('period', period);
    const theme = current.get('theme');
    if (theme === 'light' || theme === 'dark') params.set('theme', theme);
    return params;
  };

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) destroy(root, state);
    }
    document.querySelectorAll('[data-context-preview]').forEach(root => {
      if (instances.has(root)) return;
      const labels = JSON.parse(root.querySelector('[data-preview-labels]').textContent);
      const form = root.querySelector('[data-preview-form]');
      const fields = root.querySelector('[data-preview-fields]');
      const query = form.elements.query;
      const budget = form.elements.max_bytes;
      const submit = root.querySelector('[data-preview-submit]');
      const stop = root.querySelector('[data-preview-stop]');
      const adapt = root.querySelector('[data-preview-adapt]');
      const result = root.querySelector('[data-preview-result]');
      const copy = root.querySelector('[data-preview-copy]');
      const status = root.querySelector('[data-preview-status]');
      const error = root.querySelector('[data-preview-error]');
      const login = root.querySelector('[data-preview-login]');
      const state = {
        inputVersion: 0, viewVersion: 0, pending: null, last: null,
        suspended: false, destroyed: false, navigation: null, navigationFailed: false,
        events: new AbortController(),
      };
      const maxEntries = /^[1-9][0-9]*$/.test(root.dataset.maxEntries || '') ? Number(root.dataset.maxEntries) : null;
      const limitControls = Object.fromEntries(Array.from(form.querySelectorAll('[data-preview-limit]'),
        control => [control.dataset.previewLimit, control]));
      const families = Object.keys(limitControls);
      instances.set(root, state);
      const eventOptions = {signal: state.events.signal};
      const familyName = family => labels['preview_family_' + (family === 'atomic-memory' ? 'memory' : family)] || family;
      const familyCap = family => limitControls[family].options.length;
      const selectedFamilies = () => families.filter(family =>
        form.querySelector('input[name="families"][value="' + family + '"]').checked);
      function availability() {
        submit.disabled = state.suspended || state.destroyed || !!state.pending;
        stop.hidden = !state.pending;
        stop.disabled = state.suspended || state.destroyed;
        root.querySelector('[data-preview-stop-hint]').hidden = !state.pending || state.suspended;
      }
      function clearError() {
        error.hidden = true;
        login.hidden = true;
      }
      function clearValidation() {
        root.querySelectorAll('[data-preview-validation]').forEach(node => { node.textContent = ''; });
        form.querySelectorAll('[aria-invalid]').forEach(node => node.removeAttribute('aria-invalid'));
      }
      function counted(chosen, limits = null) {
        return chosen.reduce((sum, family) => sum + Number(limits ? limits[family] : limitControls[family].value), 0);
      }
      function adaptationPlan(chosen) {
        if (maxEntries === null || !chosen.length) return null;
        const kept = chosen.slice(0, maxEntries);
        const limits = {};
        for (const family of kept) {
          limits[family] = Math.min(familyCap(family), Math.max(1, Number(limitControls[family].value) || 1));
        }
        let total = counted(kept, limits);
        if (total > maxEntries) {
          for (let index = kept.length - 1; index >= 0 && total > maxEntries; index -= 1) {
            const family = kept[index];
            const cut = Math.min(limits[family] - 1, total - maxEntries);
            limits[family] -= cut;
            total -= cut;
          }
        } else {
          for (const family of kept) {
            if (total >= maxEntries) break;
            const add = Math.min(familyCap(family) - limits[family], maxEntries - total);
            limits[family] += add;
            total += add;
          }
        }
        return {kept, limits};
      }
      function applyAdaptation() {
        const plan = adaptationPlan(selectedFamilies());
        if (!plan) return;
        for (const family of families) {
          const checked = plan.kept.includes(family);
          form.querySelector('input[name="families"][value="' + family + '"]').checked = checked;
          limitControls[family].value = String(plan.limits[family] ?? 1);
        }
        edited();
      }
      function policy() {
        const chosen = selectedFamilies();
        for (const family of families) limitControls[family].disabled = !chosen.includes(family);
        const count = counted(chosen);
        const key = maxEntries === null ? 'preview_policy' :
          count > maxEntries ? 'preview_policy_over_limit' : 'preview_policy_with_limit';
        const node = root.querySelector('[data-preview-policy]');
        node.classList.toggle('text-danger', maxEntries !== null && count > maxEntries);
        node.classList.toggle('text-secondary', maxEntries === null || count <= maxEntries);
        node.textContent = format(labels[key], {
          families: chosen.map(family => familyName(family) + ' × ' + limitControls[family].value).join(' → ') || '—',
          count,
          max: maxEntries ?? '',
        });
        root.querySelector('[data-preview-policy-hint]').hidden = maxEntries === null;
        const over = maxEntries !== null && count > maxEntries;
        const canFill = maxEntries !== null && chosen.length > 0 && count < maxEntries &&
          chosen.some(family => Number(limitControls[family].value) < familyCap(family));
        adapt.hidden = maxEntries === null;
        adapt.textContent = over ? labels.preview_fit : labels.preview_fill;
        adapt.disabled = maxEntries === null || state.suspended || state.destroyed || !chosen.length || (!over && !canFill);
      }
      function stale() {
        const isStale = !!state.last && state.last.inputVersion !== state.inputVersion;
        root.querySelector('[data-preview-stale]').hidden = !isStale;
        copy.textContent = isStale || !!state.pending ? labels.preview_copy_previous : labels.preview_copy;
      }
      function edited() {
        state.inputVersion += 1;
        state.navigationFailed = false;
        clearError();
        clearValidation();
        root.querySelector('[data-preview-copy-status]').textContent = '';
        if (!state.pending) status.textContent = '';
        policy();
        stale();
      }
      function snapshot() {
        const chosen = selectedFamilies();
        const limits = {};
        for (const family of chosen) limits[family] = limitControls[family].value;
        return {
          scope: root.dataset.scope, query: query.value, families: chosen, limits, max_bytes: budget.value,
        };
      }
      function validate(values) {
        const invalid = [];
        function check(name, message, input) {
          root.querySelector('[data-preview-validation="' + name + '"]').textContent = message;
          if (message) {
            input.setAttribute('aria-invalid', 'true');
            invalid.push(input);
          } else input.removeAttribute('aria-invalid');
        }
        check('query', !values.query.trim() ? labels.preview_query_required :
          Array.from(values.query).length > 8192 ? labels.preview_query_long : '', query);
        check('families', values.families.length ? '' : labels.preview_families_required,
          form.querySelector('input[name="families"]'));
        check('max_bytes', !/^[0-9]{1,6}$/.test(values.max_bytes) ||
          Number(values.max_bytes) < 512 || Number(values.max_bytes) > 32768 ? labels.preview_budget_invalid : '', budget);
        let invalidLimit = null;
        for (const family of values.families) {
          const value = values.limits[family];
          if (!/^[0-9]{1,2}$/.test(value) || Number(value) < 1 || Number(value) > familyCap(family)) {
            check('limits', format(labels.preview_limit_invalid, {family: familyName(family), max: familyCap(family)}),
              limitControls[family]);
            invalidLimit = limitControls[family];
            break;
          }
        }
        if (!invalidLimit && maxEntries !== null && values.families.length) {
          const count = counted(values.families, values.limits);
          if (count > maxEntries) {
            const tooManyFamilies = values.families.length > maxEntries;
            check('limits', format(labels[tooManyFamilies ? 'preview_over_limit_families' : 'preview_over_limit_total'],
              {count, max: maxEntries}),
              tooManyFamilies ? form.querySelector('input[name="families"]') :
                limitControls[values.families[values.families.length - 1]]);
          }
        }
        if (invalid.length) invalid[0].focus();
        return !invalid.length;
      }
      function canPresent(request) {
        return root.isConnected && !state.destroyed && !state.suspended &&
          state.pending === request && request.scope === root.dataset.scope &&
          request.inputVersion === state.inputVersion && request.viewVersion === state.viewVersion;
      }
      function appendRow(body, values) {
        const row = document.createElement('tr');
        for (const value of values) {
          const cell = document.createElement('td');
          if (value && typeof value === 'object' && typeof value.href === 'string' && value.href.startsWith('/dashboard/')) {
            const link = document.createElement('a');
            link.href = value.href;
            link.textContent = value.text;
            cell.append(link);
          } else {
            cell.textContent = value && typeof value === 'object' ? value.text : value;
          }
          row.append(cell);
        }
        body.append(row);
      }
      function showResult(response, values) {
        state.last = {content: response.content, inputVersion: state.inputVersion};
        root.querySelector('[data-preview-content]').textContent = response.content ?? '';
        root.querySelector('[data-preview-content]').hidden = response.status === 'empty';
        root.querySelector('[data-preview-empty]').hidden = response.status !== 'empty';
        root.querySelector('[data-preview-snapshot]').textContent = format(labels.preview_snapshot, {
          scope: values.scope, query: values.query,
          families: values.families.map(family => familyName(family) + ' × ' + values.limits[family]).join(' → '),
          budget: values.max_bytes,
        });
        root.querySelector('[data-preview-bytes]').textContent = format(labels.preview_bytes, {
          used: response.content_bytes, budget: values.max_bytes,
        });
        root.querySelector('[data-preview-copy-status]').textContent = '';
        copy.disabled = response.content === null;
        const receipt = response.receipt_status === 'available' ? response.receipt : null;
        root.querySelector('[data-preview-receipt]').hidden = !receipt;
        const receiptStatus = root.querySelector('[data-preview-receipt-status]');
        receiptStatus.dataset.state = response.receipt_status;
        receiptStatus.textContent = receipt ? '' : labels[response.receipt_status === 'invalid' ?
          'preview_receipt_invalid' : 'preview_receipt_missing'];
        const selected = root.querySelector('[data-preview-selected] tbody');
        const omitted = root.querySelector('[data-preview-omitted] tbody');
        selected.replaceChildren();
        omitted.replaceChildren();
        if (receipt) {
          const sourceUrls = Array.isArray(response.selected_urls) ? response.selected_urls : [];
          receipt.selected.forEach((item, index) => {
            const address = item.artifact_address;
            const ref = address?.artifact;
            const sourceText = address ? address.scope_id + ' / ' + ref.artifact_id : '—';
            const sourceUrl = sourceUrls[index];
            appendRow(selected, [
              familyName(item.kind),
              address && typeof sourceUrl === 'string' ? {text: sourceText, href: sourceUrl} : sourceText,
              ref?.revision ?? '—', item.truncated ? labels.preview_truncated : labels.preview_complete,
              item.rendered_bytes,
            ]);
          });
          for (const group of receipt.omitted) {
            const reason = labels['preview_reason_' + group.reason];
            appendRow(omitted, [
              familyName(group.family),
              reason ? reason + ' (' + group.reason + ')' : group.reason, group.count,
            ]);
          }
          root.querySelector('[data-preview-no-selected]').hidden = receipt.selected.length !== 0;
          root.querySelector('[data-preview-no-omitted]').hidden = receipt.omitted.length !== 0;
        }
        result.hidden = false;
        stale();
      }
      function showError(httpStatus, code) {
        let key = ({
          401: 'preview_error_unauthorized', 403: 'preview_error_denied',
          404: 'preview_error_not_found', 413: 'preview_error_too_large',
          422: 'preview_error_invalid_request',
        })[httpStatus] || 'preview_error_service';
        if (httpStatus === 422 && code === 'entry_limit') key = 'preview_error_entry_limit';
        if (httpStatus === 503 && code === 'server_overloaded') key = 'preview_error_overloaded';
        if (code === 'invalid_response') key = 'preview_error_response';
        root.querySelector('[data-preview-error-text]').textContent = labels[key];
        if (httpStatus === 401) {
          const params = withCurrentPreferences(new URLSearchParams({
            scope: root.dataset.scope, lang: root.dataset.language,
          }));
          login.href = '/dashboard/context-preview?' + params;
          login.hidden = false;
        }
        error.hidden = false;
      }
      form.addEventListener('input', edited, eventOptions);
      form.addEventListener('change', edited, eventOptions);
      root.querySelectorAll('[data-preview-budget]').forEach(button => {
        button.addEventListener('click', () => {
          budget.value = button.dataset.previewBudget;
          edited();
        }, eventOptions);
      });
      adapt.addEventListener('click', applyAdaptation, eventOptions);
      stop.addEventListener('click', () => {
        const request = state.pending;
        if (!request || state.suspended || state.destroyed) return;
        // Invalidate before aborting: neither a late response nor its cleanup owns the next request.
        state.pending = null;
        request.controller.abort();
        form.removeAttribute('aria-busy');
        availability();
        stale();
        status.textContent = labels.preview_stopped;
      }, eventOptions);
      let composing = false;
      form.addEventListener('compositionstart', () => { composing = true; }, eventOptions);
      form.addEventListener('compositionend', () => { composing = false; }, eventOptions);
      form.addEventListener('submit', async event => {
        event.preventDefault();
        if (composing || state.pending || state.suspended || state.destroyed) return;
        const values = snapshot();
        clearError();
        clearValidation();
        if (!validate(values)) return;
        const request = {
          scope: values.scope, inputVersion: state.inputVersion, viewVersion: state.viewVersion,
          controller: new AbortController(),
        };
        state.pending = request;
        state.navigationFailed = false;
        availability();
        stale();
        status.textContent = labels.preview_loading;
        root.querySelector('[data-preview-copy-status]').textContent = '';
        form.setAttribute('aria-busy', 'true');
        const body = new URLSearchParams({
          scope: values.scope, query: values.query, max_bytes: values.max_bytes,
        });
        for (const family of values.families) {
          body.append('families', family);
          body.set('limit_' + family, values.limits[family]);
        }
        try {
          const presentation = withCurrentPreferences(new URLSearchParams({lang: root.dataset.language}));
          const response = await fetch('/dashboard/context-preview/run?' + presentation, {
            method: 'POST', body, credentials: 'same-origin', cache: 'no-store', signal: request.controller.signal,
          });
          if (!canPresent(request)) return;
          // Authentication middleware may return HTML instead of a JSON envelope.
          if (!response.ok) {
            let code;
            if (response.headers.get('Content-Type')?.includes('application/json')) {
              const failure = await response.json().catch(() => null);
              code = failure?.error?.code;
            }
            if (canPresent(request)) showError(response.status, code);
            return;
          }
          let prepared;
          try {
            prepared = await response.json();
          } catch {
            if (canPresent(request)) showError(502, 'invalid_response');
            return;
          }
          if (canPresent(request)) showResult(prepared, values);
        } catch {
          if (canPresent(request)) showError(503);
        } finally {
          // A stale request must still release its own lock, without clearing another instance.
          if (state.pending === request) {
            state.pending = null;
            if (root.isConnected && !state.destroyed) {
              form.removeAttribute('aria-busy');
              availability();
              stale();
              if (!state.navigationFailed) {
                status.textContent = state.suspended ? '' : request.inputVersion !== state.inputVersion ?
                  labels.preview_conditions_changed : '';
              }
            }
          }
        }
      }, eventOptions);
      copy.addEventListener('click', async () => {
        const last = state.last;
        if (!last || last.content === null) return;
        let message;
        try {
          await navigator.clipboard.writeText(last.content);
          message = labels.preview_copied;
        } catch {
          message = labels.preview_copy_failed;
        }
        if (root.isConnected && !state.suspended && state.last === last) {
          root.querySelector('[data-preview-copy-status]').textContent = message;
        }
      }, eventOptions);
      state.suspend = navigation => {
        state.navigation = navigation;
        state.navigationFailed = false;
        state.suspended = true;
        state.viewVersion += 1;
        state.inputVersion += 1;
        fields.disabled = true;
        form.reset();
        state.last = null;
        result.hidden = true;
        root.querySelector('[data-preview-content]').textContent = '';
        root.querySelector('[data-preview-snapshot]').textContent = '';
        root.querySelector('[data-preview-selected] tbody').replaceChildren();
        root.querySelector('[data-preview-omitted] tbody').replaceChildren();
        root.querySelector('[data-preview-copy-status]').textContent = '';
        clearError();
        clearValidation();
        status.textContent = '';
        policy();
        availability();
      };
      state.resume = (failed = true) => {
        state.navigation = null;
        state.suspended = false;
        fields.disabled = false;
        if (failed) {
          state.navigationFailed = true;
          status.textContent = labels.preview_navigation_failed;
        }
        availability();
        policy();
      };
      fields.disabled = false;
      policy();
      availability();
    });
  }
  function destroy(root, state) {
    state.destroyed = true;
    state.viewVersion += 1;
    state.events.abort();
    state.pending?.controller.abort();
    instances.delete(root);
  }
  document.addEventListener('htmx:beforeRequest', event => {
    for (const [root, state] of instances) {
      if (event.detail.target?.contains(root)) state.suspend(event.detail.xhr);
    }
  });
  document.addEventListener('htmx:historyCacheMiss', event => {
    const xhr = event.detail.xhr;
    for (const [root, state] of instances) {
      if (!root.isConnected || state.destroyed) continue;
      state.suspend(xhr);
      xhr.addEventListener('error', () => {
        if (root.isConnected && !state.destroyed && state.suspended && state.navigation === xhr) state.resume();
      }, {once: true});
    }
  });
  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    for (const [root, state] of instances) {
      if (root.isConnected && !state.destroyed && state.suspended && state.navigation === event.detail.xhr) {
        state.resume();
      }
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    for (const [root, state] of instances) {
      if (root.isConnected && state.suspended && state.navigation === event.detail.xhr) state.resume();
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt === root || event.detail.elt.contains(root)) destroy(root, state);
    }
  });
  window.addEventListener('pagehide', () => {
    for (const [, state] of instances) state.suspend(null);
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted) {
      for (const [, state] of instances) state.resume(false);
    }
    mount();
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
