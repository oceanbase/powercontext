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
  const root = document.currentScript.closest('[data-context-preview]');
  const workspace = root.closest('#workspace');
  const form = root.querySelector('form');
  const question = form.elements.query;
  const budget = form.elements.max_bytes;
  const families = form.querySelector('fieldset');
  const limits = JSON.parse(families.dataset.limits);
  const hint = form.querySelector('#preview-limit');
  const familyError = form.querySelector('#preview-family-error');
  const submit = form.querySelector('[type=submit]');
  const idle = root.querySelector('[data-preview-idle]');
  const result = root.querySelector('[data-preview-result]');
  const status = root.querySelector('[data-preview-status]');
  const error = root.querySelector('[data-preview-error]');
  let pending;
  let navigating;

  function clear() {
    pending?.abort();
    pending = null;
    submit.disabled = Boolean(navigating);
    status.textContent = '';
    result.replaceChildren();
    idle.hidden = false;
    error.hidden = true;
  }

  function validate({changed, reset = false} = {}) {
    const count = families.querySelectorAll(':checked').length;
    const limit = limits[count];
    if (!changed || families.contains(changed)) {
      const {one, two, maximum} = hint.dataset;
      if (limit) {
        hint.textContent = `${maximum} ${limit === 1 ? one : two}`.trim();
        familyError.textContent = '';
      } else {
        hint.textContent = '';
        familyError.textContent = count ? maximum : familyError.dataset.required;
      }
    }
    const checks = [
      [question, 'preview-question-error', !question.value.trim() || [...question.value].length > 8192],
      [families, 'preview-family-error', !limit],
      [budget, 'preview-budget-error', !budget.validity.valid],
    ];
    let firstInvalid;
    for (const [input, id, failed] of checks) {
      if (changed && !input.contains(changed)) continue;
      const invalid = failed && !reset;
      if (invalid) firstInvalid ??= input;
      input.setAttribute('aria-invalid', invalid);
      input.classList.toggle('is-invalid', invalid);
      form.querySelector('#' + id).classList.toggle('d-block', invalid);
    }
    return firstInvalid;
  }

  form.addEventListener('input', event => {
    clear();
    validate({changed: event.target});
  });
  for (const button of form.querySelectorAll('[data-budget]')) {
    button.addEventListener('click', () => {
      if (budget.value === button.dataset.budget) return;
      budget.value = button.dataset.budget;
      budget.dispatchEvent(new Event('input', {bubbles: true}));
    });
  }

  function showResponse(html) {
    const fragment = document.createElement('template');
    fragment.innerHTML = html;
    const text = fragment.content.querySelector('[data-content]');
    const empty = fragment.content.querySelector('[data-preview-empty]');
    if (text) {
      const content = JSON.parse(text.dataset.content);
      text.removeAttribute('data-content');
      text.textContent = content;
      const feedback = fragment.content.querySelector('[data-copy-status]');
      fragment.content.querySelector('[data-copy]').addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(content);
          feedback.textContent = feedback.dataset.copied;
        } catch {
          feedback.textContent = feedback.dataset.failed;
        }
      });
    } else if (!empty) {
      throw new Error('Invalid preview response');
    }
    result.replaceChildren(fragment.content);
    status.textContent = empty ? '' : status.dataset.ready;
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (pending || navigating) return;
    clear();
    const invalid = validate();
    if (invalid) {
      (invalid === families ? families.querySelector('input') : invalid).focus();
      return;
    }

    const controller = new AbortController();
    pending = controller;
    submit.disabled = true;
    idle.hidden = true;
    status.textContent = status.dataset.loading;
    try {
      const response = await fetch(form.action, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: {'Content-Type': 'application/json'},
        signal: controller.signal,
        body: JSON.stringify({
          scope_id: form.dataset.scope, query: question.value, max_bytes: budget.valueAsNumber,
          families: new FormData(form).getAll('family'),
        }),
      });
      if (!response.ok) throw response;
      const html = await response.text();
      if (pending === controller && root.isConnected) showResponse(html);
    } catch (failure) {
      if (pending !== controller || !root.isConnected) return;
      const code = failure.status;
      status.textContent = '';
      error.querySelector('a').hidden = code !== 401;
      const messages = {401: '', 403: error.dataset.denied, 422: error.dataset.invalid};
      error.querySelector('span').textContent = messages[code] ?? error.dataset.failed;
      error.hidden = false;
    } finally {
      if (pending === controller) {
        pending = null;
        submit.disabled = false;
        if (root.isConnected && result.getBoundingClientRect().top >= window.innerHeight) {
          result.closest('section').scrollIntoView({block: 'start'});
        }
      }
    }
  });

  // Invalidate immediately, even while the Scope picker is waiting for the new workspace.
  workspace.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target !== workspace) return;
    navigating = event.detail.xhr;
    clear();
    if (event.target.matches('.scope-form')) {
      form.reset();
      validate({reset: true});
    }
  });
  workspace.addEventListener('htmx:afterRequest', event => {
    if (event.detail.xhr !== navigating) return;
    navigating = null;
    submit.disabled = false;
  });
  root.addEventListener('htmx:beforeCleanupElement', () => pending?.abort());
  submit.disabled = false;
})();
