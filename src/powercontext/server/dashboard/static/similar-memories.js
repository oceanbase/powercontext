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
function openComparison(dialog) {
  if (dialog.open) return;
  const {scope, artifact, revision, lang} = dialog.dataset;
  const suggestions = dialog.querySelector('[data-suggestions]');
  const comparison = dialog.querySelector('[data-comparison]');
  const message = dialog.querySelector('[data-message]');
  const retry = dialog.querySelector('[data-retry]');
  const lifetime = new AbortController();
  const options = {signal: lifetime.signal};
  let pending;
  let selected;

  function close() {
    lifetime.abort();
    pending?.abort();
    suggestions.replaceChildren();
    comparison.replaceChildren();
    message.textContent = '';
    retry.hidden = true;
    dialog.close();
  }

  async function load(button) {
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const current = () => dialog.open && dialog.isConnected && !controller.signal.aborted;
    const params = new URLSearchParams({scope, artifact, revision, lang});
    if (button) {
      params.set('other', button.dataset.other);
      params.set('other_revision', button.dataset.otherRevision);
    }
    selected?.setAttribute('aria-pressed', 'false');
    selected = button;
    comparison.replaceChildren();
    const preview = dialog.querySelector('[data-source-preview]');
    if (preview) preview.hidden = !!button;
    message.textContent = dialog.dataset.loading;
    retry.hidden = true;
    dialog.querySelector('.similar-body').scrollTop = 0;
    try {
      const response = await fetch('/dashboard/notes/similar?' + params, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (!current()) return;
      if ([401, 403].includes(response.status)) {
        suggestions.replaceChildren();
        selected = null;
        message.textContent = dialog.dataset.denied;
        return;
      }
      const inactive = response.headers.has('X-Dashboard-Memory-Inactive');
      if (inactive || [404, 410].includes(response.status)) {
        message.textContent = inactive ? dialog.dataset.inactive : dialog.dataset.unavailable;
        retry.hidden = false;
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      const template = document.createElement('template');
      template.innerHTML = await response.text();
      const section = template.content.firstElementChild;
      if (!current()) return;
      if (!section || section.dataset.scope !== scope || section.dataset.artifact !== artifact
          || section.dataset.revision !== revision || section.dataset.other !== button?.dataset.other
          || section.dataset.otherRevision !== button?.dataset.otherRevision) {
        throw new Error('unexpected comparison');
      }
      message.textContent = '';
      (button ? comparison : suggestions).replaceChildren(section);
      button?.setAttribute('aria-pressed', 'true');
      section.focus({preventScroll: true});
    } catch {
      if (!current()) return;
      message.textContent = button ? dialog.dataset.compareError : dialog.dataset.searchError;
      retry.hidden = false;
    }
  }

  dialog.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button?.hasAttribute('data-similar-close')) close();
    else if (button === retry) void load(selected);
    else if (button?.hasAttribute('data-other')) void load(button);
  }, options);
  dialog.addEventListener('cancel', close, options);
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target?.contains(dialog)) close();
  }, options);
  dialog.addEventListener('htmx:beforeCleanupElement', event => {
    if (event.detail.elt.contains(dialog)) close();
  }, options);
  window.addEventListener('popstate', close, options);
  window.addEventListener('pagehide', close, options);
  dialog.showModal();
  void load();
}

document.addEventListener('click', event => {
  if (event.target.closest('[data-find-similar]')) openComparison(document.getElementById('similar-memories'));
});
