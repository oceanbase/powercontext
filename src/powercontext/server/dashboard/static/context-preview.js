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
  const FIELDS = ['query', 'families', 'max_bytes'];

  function validate(form, messages) {
    const errors = {};
    const query = form.elements.query.value;
    if (!/\P{White_Space}/u.test(query)) errors.query = messages.queryBlank;
    else if ([...query].length > 8192) errors.query = messages.queryLong;
    if (!form.querySelector('input[name="families"]:checked')) errors.families = messages.familiesEmpty;
    const budget = form.elements.max_bytes;
    const value = budget.value;
    if (budget.validity.badInput || !/^[0-9]{1,5}$/.test(value) || Number(value) < 512 || Number(value) > 32768) {
      errors.max_bytes = messages.budgetRange;
    }
    return errors;
  }

  function setError(root, field, message) {
    root.querySelector(`[data-field-error="${field}"]`).textContent = message || '';
    root.querySelectorAll(`[name="${field}"]`).forEach(input => {
      input.setAttribute('aria-invalid', String(Boolean(message)));
      input.classList.toggle('is-invalid', Boolean(message));
    });
  }

  function showErrors(root, errors) {
    for (const field of FIELDS) setError(root, field, errors[field]);
    const first = FIELDS.find(field => errors[field]);
    if (first) root.querySelector(`[name="${first}"]`).focus();
    return Boolean(first);
  }

  function showAlert(root, message, link) {
    const box = document.createElement('div');
    box.className = 'alert alert-danger';
    box.setAttribute('role', 'alert');
    box.textContent = message;
    if (link) {
      const anchor = document.createElement('a');
      anchor.href = link;
      anchor.className = 'ms-1';
      anchor.textContent = root.dataset.msgSignIn;
      box.append(anchor);
    }
    root.querySelector('[data-preview-result]').replaceChildren(box);
  }

  function setRunning(root, state, running) {
    state.running = running;
    const button = root.querySelector('[data-preview-submit]');
    button.disabled = running || Boolean(state.navigation);
    button.textContent = running ? root.dataset.msgRunning : root.dataset.msgRun;
    root.setAttribute('aria-busy', String(running));
  }

  function cancel(root, state) {
    state.seq += 1;
    state.controller?.abort();
    state.controller = null;
    if (root.isConnected) setRunning(root, state, false);
  }

  function clear(root) {
    const result = root.querySelector('[data-preview-result]');
    result.replaceChildren();
    result.removeAttribute('data-stale');
    root.querySelector('[data-preview-stale]').hidden = true;
  }

  async function copy(root, fragment) {
    const status = fragment.querySelector('[data-preview-copy-status]');
    const output = fragment.querySelector('[data-preview-output]');
    const exact = output.textContent;
    try {
      await navigator.clipboard.writeText(exact);
      status.textContent = root.dataset.msgCopied;
      return;
    } catch {
      // Outside secure contexts, use a copy event to avoid textarea newline normalization.
    }
    if (!fragment.isConnected) return;
    const selection = window.getSelection();
    selection.selectAllChildren(output);
    let copied = false;
    const write = event => {
      event.clipboardData.setData('text/plain', exact);
      event.preventDefault();
      copied = true;
    };
    document.addEventListener('copy', write);
    try {
      copied = document.execCommand('copy') && copied;
    } catch {
      copied = false;
    } finally {
      document.removeEventListener('copy', write);
    }
    if (copied) selection.removeAllRanges();
    status.textContent = copied ? root.dataset.msgCopied : root.dataset.msgCopyFailed;
  }

  async function submit(root, state) {
    const form = root.querySelector('[data-preview-form]');
    if (state.running || state.navigation) return;
    if (showErrors(root, validate(form, {
      queryBlank: root.dataset.msgQueryBlank,
      queryLong: root.dataset.msgQueryLong,
      familiesEmpty: root.dataset.msgFamiliesEmpty,
      budgetRange: root.dataset.msgBudgetRange,
    }))) return;
    state.seq += 1;
    const seq = state.seq;
    const controller = new AbortController();
    state.controller = controller;
    clear(root);
    setRunning(root, state, true);
    const current = () => root.isConnected && state.seq === seq;
    try {
      const response = await fetch(root.dataset.runUrl, {
        method: 'POST', body: new FormData(form), credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      const text = await response.text();
      if (!current()) return;
      const content = document.createElement('template');
      content.innerHTML = text;
      const fragment = content.content.querySelector('[data-preview-fragment]');
      if (fragment && fragment.dataset.previewScope === root.dataset.scope) {
        const result = root.querySelector('[data-preview-result]');
        // Parsing <pre> strips the first newline and normalizes CRLF.
        const raw = fragment.querySelector('[data-preview-raw-text]');
        if (raw) fragment.querySelector('[data-preview-output]').textContent = JSON.parse(raw.textContent);
        result.replaceChildren(fragment);
        htmx.process(result);
        result.querySelector('[data-preview-copy]')?.addEventListener('click', () => copy(root, fragment));
      } else if (response.status === 401) {
        showAlert(root, root.dataset.msgAuthRequired, root.dataset.signInUrl);
      } else {
        showAlert(root, root.dataset.msgServiceError);
      }
    } catch (error) {
      if (current() && error.name !== 'AbortError') showAlert(root, root.dataset.msgServiceError);
    } finally {
      if (current()) {
        state.controller = null;
        setRunning(root, state, false);
      }
    }
  }

  function edited(root, state, field) {
    setError(root, field, '');
    const banner = root.querySelector('[data-preview-stale]');
    if (state.running) {
      cancel(root, state);
      clear(root);
      banner.textContent = root.dataset.msgCancelled;
      banner.hidden = false;
      return;
    }
    const result = root.querySelector('[data-preview-result]');
    const shown = result.querySelector('[data-preview-fragment]')?.dataset.previewState;
    if (shown === 'ready' || shown === 'empty') {
      result.setAttribute('data-stale', '');
      banner.textContent = root.dataset.msgStale;
      banner.hidden = false;
    } else {
      clear(root);
    }
  }

  function reset(root, state) {
    cancel(root, state);
    root.querySelector('[data-preview-form]').reset();
    showErrors(root, {});
    clear(root);
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        cancel(root, state);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-context-preview]').forEach(root => {
      if (instances.has(root)) return;
      const state = {seq: 0, controller: null, running: false, navigation: null};
      instances.set(root, state);
      const form = root.querySelector('[data-preview-form]');
      root.querySelector('[data-preview-submit]').addEventListener('click', event => {
        if (event.detail > 1) event.preventDefault();
      });
      form.addEventListener('keydown', event => {
        if (event.repeat && event.key === 'Enter' && event.target.name !== 'query') event.preventDefault();
      });
      form.addEventListener('submit', event => {
        event.preventDefault();
        void submit(root, state);
      });
      form.addEventListener('input', event => {
        const name = event.target.name;
        if (FIELDS.includes(name)) edited(root, state, name);
      });
      setRunning(root, state, false);
    });
  }

  document.addEventListener('htmx:beforeRequest', event => {
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      state.navigation = event.detail.xhr;
      cancel(root, state);
      clear(root);
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    for (const [root, state] of instances) {
      if (!root.isConnected || state.navigation !== event.detail.xhr) continue;
      state.navigation = null;
      setRunning(root, state, false);
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      cancel(root, state);
      clear(root);
      instances.delete(root);
    }
  });
  // History snapshots and back/forward restores must not keep prepared text or stale inputs.
  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) reset(root, state);
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) reset(root, state);
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
