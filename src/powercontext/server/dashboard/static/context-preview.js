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
  const previews = new WeakMap();

  function mount() {
    const root = document.querySelector('[data-context-preview]');
    if (!root || previews.has(root)) return;
    const field = name => root.querySelector(`[data-${name}]`);
    const form = root.querySelector('form');
    const submit = form.querySelector('button');
    const copy = field('copy');
    const status = field('status');
    const question = form.elements.namedItem('question');
    const budget = form.elements.namedItem('budget');
    const sources = new Map(Array.from(form.querySelectorAll('[name=family]'), input =>
      [input.value, input.labels[0].textContent.trim()]));
    sources.set('atomic-memory', sources.get('memory'));
    const reasons = new Map(Array.from(field('reasons').content.children, node =>
      [node.dataset.reason, node.textContent]));
    let controller;

    function scopeMatchesPicker() {
      const picker = document.querySelector('#scope');
      return !picker || picker.value === form.elements.namedItem('scope').value;
    }

    function clear() {
      controller?.abort();
      controller = null;
      submit.disabled = !scopeMatchesPicker();
      field('result').hidden = copy.hidden = true;
      for (const key of ['content', 'bytes', 'selected', 'omitted']) field(key).replaceChildren();
      status.textContent = '';
      form.querySelectorAll('[role=alert]').forEach(node => { node.hidden = true; });
      form.querySelectorAll('[aria-invalid]').forEach(node => node.removeAttribute('aria-invalid'));
    }

    function validate(data) {
      const errors = [];
      function invalid(key, control) {
        root.querySelector(`#preview-${key}-error`).hidden = false;
        control.setAttribute('aria-invalid', 'true');
        errors.push(control);
      }
      if (!question.value.trim() || question.value.length > 8192) invalid('question', question);
      if (!data.has('family')) invalid('family', form.querySelector('[name=family]'));
      if (!/^\d{1,5}$/.test(budget.value) || !budget.validity.valid) invalid('budget', budget);
      errors[0]?.focus();
      return errors.length === 0;
    }

    function item(list, text, title) {
      const node = document.createElement('li');
      node.className = 'list-group-item py-2 px-3 small';
      node.textContent = text;
      if (title) node.title = title;
      field(list).append(node);
    }

    function render({content, bytes, budget, receipt}) {
      status.textContent = '';
      field('bytes').textContent = `${bytes} / ${budget} UTF-8 ${root.dataset.unit}`;
      field('content').textContent = content;
      field('content').hidden = copy.hidden = !content;
      field('empty').hidden = Boolean(content);
      field('no-receipt').hidden = Boolean(receipt);
      field('fit').hidden = Boolean(content) || !receipt?.omitted.some(group =>
        ['below_min_bytes', 'no_fitting_truncation'].includes(group.reason));
      field('selected-group').hidden = !receipt?.selected.length;
      field('omitted-group').hidden = !receipt?.omitted.length;
      if (receipt) {
        for (const selected of receipt.selected) {
          const address = selected.artifact_address;
          const ref = address?.artifact;
          const family = ref?.family || selected.kind;
          const label = sources.get(family) || family;
          const scope = address && address.scope_id !== form.elements.namedItem('scope').value
            ? `${address.scope_id} / ` : '';
          const source = ref
            ? `${scope}${label} · ${ref.artifact_id} · ${root.dataset.revision} ${ref.revision}`
            : `${label} · ${root.dataset.unavailable}`;
          item('selected', `${source} · ${selected.truncated ? root.dataset.truncated : root.dataset.full}`, address?.scope_id);
        }
        for (const {family, reason, count} of receipt.omitted) {
          const label = sources.get(family) || family;
          const reasonText = reasons.get(reason) || reason;
          const summary = reason === 'not_retrieved'
            ? `${label} · ${reasonText}`
            : `${label} · ${reasonText} × ${count}`;
          item('omitted', summary, reason);
        }
      }
      field('result').hidden = false;
    }

    form.addEventListener('input', clear);
    document.querySelector('#scope')?.addEventListener('change', () => {
      if (!scopeMatchesPicker()) {
        clear();
        submit.disabled = true;
      } else if (!controller) {
        submit.disabled = false;
      }
    });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (submit.disabled || !scopeMatchesPicker()) return;
      clear();
      const data = new FormData(form);
      if (!validate(data)) return;
      submit.disabled = true;
      status.textContent = root.dataset.loading;
      const current = new AbortController();
      controller = current;
      const active = () => root.isConnected && controller === current;
      try {
        const response = await fetch(form.action, {
          method: 'POST', body: data, credentials: 'same-origin', cache: 'no-store',
          redirect: 'error', signal: current.signal,
        });
        if (!active()) return;
        if ([401, 403].includes(response.status)) {
          status.textContent = root.dataset.denied;
          return;
        }
        if (response.status === 422) {
          const detail = await response.json().catch(() => null);
          const cap = Number(detail?.max_entries);
          if (Number.isInteger(cap) && cap >= 1 && root.dataset.entryLimit) {
            status.textContent = root.dataset.entryLimit.replace('{limit}', String(cap));
          } else {
            status.textContent = detail?.message || root.dataset.failed;
          }
          return;
        }
        if (!response.ok) throw new Error('prepare_failed');
        const result = await response.json();
        if (active()) render(result);
      } catch {
        if (active()) status.textContent = root.dataset.failed;
      } finally {
        if (active()) submit.disabled = false;
      }
    });

    copy.addEventListener('click', async () => {
      const current = controller;
      try {
        await navigator.clipboard.writeText(field('content').textContent);
        if (controller === current) status.textContent = root.dataset.copied;
      } catch {
        if (controller === current) status.textContent = root.dataset.copyFailed;
      }
    });
    previews.set(root, {
      reset() {
        clear();
        form.reset();
      },
      suspend() {
        clear();
        submit.disabled = true;
      },
      resume() {
        if (root.isConnected && !controller) submit.disabled = !scopeMatchesPicker();
      },
    });
  }

  function reset(container) {
    const root = container?.querySelector('[data-context-preview]');
    if (root) previews.get(root)?.reset();
  }
  document.addEventListener('htmx:beforeRequest', event => {
    const root = event.detail.target?.querySelector('[data-context-preview]');
    if (!root) return;
    const api = previews.get(root);
    if (!api) return;
    api.suspend();
    const {xhr} = event.detail;
    const done = ev => {
      if (ev.detail.xhr !== xhr) return;
      document.removeEventListener('htmx:afterRequest', done);
      document.removeEventListener('htmx:sendAbort', done);
      api.resume();
    };
    document.addEventListener('htmx:afterRequest', done);
    document.addEventListener('htmx:sendAbort', done);
  });
  document.addEventListener('htmx:beforeHistorySave', () => reset(document));
  window.addEventListener('pagehide', () => reset(document));
  document.addEventListener('DOMContentLoaded', mount);
  document.addEventListener('htmx:load', mount);
})();
