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

  function setFeedback(root, message) {
    const feedback = root.querySelector('[data-similar-feedback]');
    if (!feedback) return;
    feedback.textContent = message || '';
    feedback.hidden = !message;
  }

  function clearAll(root, state, message = '') {
    state.searchToken += 1;
    state.compareToken += 1;
    state.searchController?.abort();
    state.compareController?.abort();
    state.searchController = null;
    state.compareController = null;
    root.querySelector('[data-similar-results]')?.replaceChildren();
    root.querySelector('[data-compare-panel]')?.replaceChildren();
    const trigger = root.querySelector('[data-similar-search]');
    if (trigger) trigger.disabled = false;
    root.removeAttribute('aria-busy');
    setFeedback(root, message);
  }

  function clearAccessLost(sourceRoot, allScopes = false) {
    const scope = sourceRoot.dataset.scope;
    const fallbackMessage = sourceRoot.dataset.denied || '';
    for (const [instanceRoot, instanceState] of instances) {
      if (!instanceRoot.isConnected) {
        clearAll(instanceRoot, instanceState);
        instances.delete(instanceRoot);
        continue;
      }
      if (!allScopes && instanceRoot.dataset.scope !== scope) continue;
      clearAll(instanceRoot, instanceState, instanceRoot.dataset.denied || fallbackMessage);
    }
  }

  function resetPressed(root, activeButton = null) {
    root.querySelectorAll('[data-compare-trigger]').forEach(button => {
      button.setAttribute('aria-pressed', button === activeButton ? 'true' : 'false');
    });
  }

  function renderClientRetry(container, message, retryAttr, retryLabel, extraUrl = null) {
    container.replaceChildren();
    const alert = document.createElement('div');
    alert.className = 'alert alert-warning py-2 px-3 mt-3 mb-0';
    alert.setAttribute('role', 'alert');
    const text = document.createElement('p');
    text.className = 'mb-2';
    text.textContent = message;
    alert.appendChild(text);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-sm';
    button.setAttribute(retryAttr, '');
    if (extraUrl) button.dataset.compareUrl = extraUrl;
    button.textContent = retryLabel;
    alert.appendChild(button);
    container.appendChild(alert);
  }

  async function loadSimilar(root, state) {
    if (!root.isConnected || state.suspended) return;
    state.searchController?.abort();
    const controller = new AbortController();
    state.searchController = controller;
    const token = ++state.searchToken;
    const trigger = root.querySelector('[data-similar-search]');
    const results = root.querySelector('[data-similar-results]');
    if (trigger) trigger.disabled = true;
    root.setAttribute('aria-busy', 'true');
    setFeedback(root, root.dataset.loading);
    const deadline = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(root.dataset.similarUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.suspended || state.searchToken !== token || state.searchController !== controller) {
        return;
      }
      if (response.status === 401 || response.status === 403) {
        clearAccessLost(root, response.status === 401);
        return;
      }
      const html = await response.text();
      if (!root.isConnected || state.suspended || state.searchToken !== token || state.searchController !== controller) {
        return;
      }
      const template = document.createElement('template');
      template.innerHTML = html;
      const fragment = template.content.querySelector('[data-similar-fragment]');
      if (
        !fragment ||
        fragment.dataset.scope !== root.dataset.scope ||
        fragment.dataset.artifact !== root.dataset.artifact ||
        fragment.dataset.revision !== root.dataset.revision
      ) {
        throw new Error('foreign_fragment');
      }
      if (fragment.dataset.similarAccessLost === '1') {
        clearAccessLost(root, false);
        return;
      }
      results.replaceChildren(template.content);
      setFeedback(root, state.compareController ? root.dataset.compareLoading : '');
    } catch {
      if (!root.isConnected || state.suspended || state.searchToken !== token || state.searchController !== controller) {
        return;
      }
      setFeedback(root, state.compareController ? root.dataset.compareLoading : '');
      renderClientRetry(results, root.dataset.error, 'data-similar-retry', root.dataset.retry);
    } finally {
      clearTimeout(deadline);
      if (state.searchController === controller) {
        state.searchController = null;
        if (root.isConnected && !state.suspended) {
          if (trigger) trigger.disabled = false;
          root.removeAttribute('aria-busy');
        }
      }
    }
  }

  async function loadCompare(root, state, url, triggerButton = null) {
    if (!root.isConnected || state.suspended || !url) return;
    state.compareController?.abort();
    const controller = new AbortController();
    state.compareController = controller;
    const token = ++state.compareToken;
    const panel = root.querySelector('[data-compare-panel]');
    resetPressed(root, triggerButton);
    setFeedback(root, root.dataset.compareLoading);
    const deadline = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(url, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.suspended || state.compareToken !== token || state.compareController !== controller) {
        return;
      }
      if (response.status === 401 || response.status === 403) {
        clearAccessLost(root, response.status === 401);
        return;
      }
      const html = await response.text();
      if (!root.isConnected || state.suspended || state.compareToken !== token || state.compareController !== controller) {
        return;
      }
      const template = document.createElement('template');
      template.innerHTML = html;
      const fragment = template.content.querySelector('[data-compare-fragment]');
      if (
        !fragment ||
        fragment.dataset.scope !== root.dataset.scope ||
        fragment.dataset.leftArtifact !== root.dataset.artifact ||
        fragment.dataset.leftRevision !== root.dataset.revision
      ) {
        throw new Error('foreign_fragment');
      }
      if (fragment.dataset.compareAccessLost === '1') {
        clearAccessLost(root, false);
        return;
      }
      panel.replaceChildren(template.content);
      setFeedback(root, state.searchController ? root.dataset.loading : '');
    } catch {
      if (!root.isConnected || state.suspended || state.compareToken !== token || state.compareController !== controller) {
        return;
      }
      setFeedback(root, state.searchController ? root.dataset.loading : '');
      renderClientRetry(panel, root.dataset.compareError, 'data-compare-retry', root.dataset.retry, url);
    } finally {
      clearTimeout(deadline);
      if (state.compareController === controller) {
        state.compareController = null;
      }
    }
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        clearAll(root, state);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-memory-compare]').forEach(root => {
      if (instances.has(root)) return;
      const state = {
        searchController: null,
        compareController: null,
        searchToken: 0,
        compareToken: 0,
        suspended: false,
        navigation: null,
      };
      instances.set(root, state);
      // Do NOT run any search on mount; wait for an explicit user click.
      root.addEventListener('click', event => {
        const searchButton = event.target.closest('[data-similar-search], [data-similar-retry]');
        if (searchButton && root.contains(searchButton)) {
          event.preventDefault();
          void loadSimilar(root, state);
          return;
        }
        const compareButton = event.target.closest('[data-compare-trigger], [data-compare-retry]');
        if (compareButton && root.contains(compareButton)) {
          event.preventDefault();
          void loadCompare(root, state, compareButton.dataset.compareUrl, compareButton);
          return;
        }
        const closeButton = event.target.closest('[data-compare-close]');
        if (closeButton && root.contains(closeButton)) {
          event.preventDefault();
          state.compareToken += 1;
          state.compareController?.abort();
          state.compareController = null;
          root.querySelector('[data-compare-panel]')?.replaceChildren();
          resetPressed(root, null);
          setFeedback(root, state.searchController ? root.dataset.loading : '');
        }
      });
    });
  }

  document.addEventListener('change', event => {
    if (event.target?.id !== 'scope') return;
    const nextScope = event.target.value || '';
    for (const [root, state] of instances) {
      if (nextScope !== root.dataset.scope) {
        state.suspended = true;
        clearAll(root, state);
      }
    }
  });

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const scope = url.searchParams.get('scope');
      const scopeChanged = url.searchParams.has('scope') && scope !== root.dataset.scope;
      const artifact = url.searchParams.get('artifact');
      const revision = url.searchParams.get('revision');
      const recordChanged =
        (url.searchParams.has('artifact') && artifact !== root.dataset.artifact) ||
        (url.searchParams.has('revision') && revision !== root.dataset.revision);
      if (url.pathname !== location.pathname || scopeChanged || recordChanged) {
        state.suspended = true;
        state.navigation = event.detail.xhr;
        clearAll(root, state);
      }
    }
  });

  document.addEventListener('htmx:afterRequest', event => {
    const {xhr} = event.detail;
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended || state.navigation !== xhr) continue;
      state.navigation = null;
      state.suspended = false;
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      clearAll(root, state);
      instances.delete(root);
    }
  });

  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) {
      state.suspended = true;
      clearAll(root, state);
    }
  });

  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
