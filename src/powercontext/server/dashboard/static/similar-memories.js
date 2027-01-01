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
  // One request per panel. A response counts only while its request is still the panel's current one.
  const requests = new WeakMap();
  const retries = new WeakMap();
  const part = (panel, name) => panel.querySelector(`[data-similar-${name}]`);

  function report(panel, message, retry = null) {
    part(panel, 'status').textContent = message;
    part(panel, 'feedback').hidden = !message;
    part(panel, 'retry').hidden = !retry;
    retries.set(panel, retry);
  }

  function clear(panel) {
    requests.get(panel)?.controller.abort();
    requests.delete(panel);
    part(panel, 'results').replaceChildren();
    part(panel, 'comparison').replaceChildren();
    part(panel, 'close').hidden = true;
    report(panel, '');
  }

  function clearAll(container = document) {
    container.querySelectorAll('[data-similar-memories]').forEach(clear);
  }

  // Every mounted layout shows the same Scope, so losing access empties all of them and drops their pending answers.
  function revokeAll() {
    document.querySelectorAll('[data-similar-memories]').forEach(panel => {
      const used = !part(panel, 'close').hidden || !part(panel, 'feedback').hidden;
      clear(panel);
      if (used) report(panel, panel.dataset.denied);
    });
  }

  function accessLost() {
    document.dispatchEvent(new CustomEvent('dashboard:access-lost'));
  }

  async function load(panel, url, name) {
    // Repeating a request that is still running would only spend another search.
    if (requests.get(panel)?.url === url) return;
    if (name === 'results') clear(panel);
    requests.get(panel)?.controller.abort();
    const request = {url, controller: new AbortController()};
    requests.set(panel, request);
    const searching = name === 'results';
    const output = part(panel, name);
    output.replaceChildren();
    part(panel, 'close').hidden = false;
    report(panel, searching ? panel.dataset.searching : panel.dataset.comparing);
    if (!searching) part(panel, 'feedback').scrollIntoView({block: 'nearest'});

    let status = 0;
    let fragment = null;
    try {
      const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store', signal: request.controller.signal});
      status = response.status;
      const template = document.createElement('template');
      template.innerHTML = await response.text();
      fragment = part(template.content, 'fragment');
    } catch {
      // A failed connection reports the same retryable outcome as an unusable response.
    }
    if (requests.get(panel) !== request || !panel.isConnected) return;
    requests.delete(panel);
    // A missing revision is named in a fragment. A 404 without one means that the Scope itself is out of reach.
    if (status === 401 || status === 403 || (status === 404 && !fragment)) {
      accessLost();
      return;
    }
    if (!fragment) {
      report(panel, searching ? panel.dataset.searchFailed : panel.dataset.compareFailed, () => load(panel, url, name));
      return;
    }
    report(panel, '');
    output.replaceChildren(fragment);
    if (!searching) fragment.scrollIntoView({block: 'nearest'});
    // Announce the outcome, unless the reader has moved on to another control.
    const focused = document.activeElement;
    if (focused === document.body || panel.contains(focused)) fragment.querySelector('h3').focus({preventScroll: true});
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-similar-memories] button');
    // The second click of a double click belongs to the action the first one started.
    if (!button || event.detail > 1) return;
    const panel = button.closest('[data-similar-memories]');
    const {similarSearch, similarCompare, similarRetry, similarClose, similarCloseComparison} = button.dataset;
    if (similarSearch !== undefined) void load(panel, panel.dataset.url, 'results');
    else if (similarCompare) void load(panel, similarCompare, 'comparison');
    else if (similarRetry !== undefined) void retries.get(panel)?.();
    else if (similarClose !== undefined) {
      clear(panel);
      part(panel, 'search').focus();
    } else if (similarCloseComparison !== undefined) {
      part(panel, 'comparison').replaceChildren();
      part(panel, 'results').querySelector('h3')?.focus();
    }
  });

  // Any request of the page can be the first to learn that access is gone. Scripts that fetch on their own announce it.
  document.addEventListener('dashboard:access-lost', revokeAll);
  document.addEventListener('htmx:beforeOnLoad', event => {
    if ([401, 403].includes(event.detail.xhr.status)) accessLost();
  });

  // Leaving the memory, its Scope or the page drops private text and any response still on its way.
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target) clearAll(event.detail.target);
  });
  window.addEventListener('popstate', () => clearAll());
  window.addEventListener('pagehide', () => clearAll());
})();
