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
  const DEADLINE_MS = 25000;

  const region = (root, name) => root.querySelector(`[data-similar-${name}-region]`);

  function failure(message, retryLabel, attribute) {
    const alert = document.createElement('div');
    alert.className = 'mt-2';
    alert.setAttribute('role', 'alert');
    const text = document.createElement('p');
    text.className = 'mb-2';
    text.textContent = message;
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'btn btn-sm';
    retry.setAttribute(attribute, '');
    retry.textContent = retryLabel;
    alert.append(text, retry);
    return alert;
  }

  function abort(state) {
    state.searchController?.abort();
    state.compareController?.abort();
    state.searchSeq += 1;
    state.compareSeq += 1;
  }

  function clear(root, state) {
    abort(state);
    state.trigger = null;
    state.compareTarget = null;
    region(root, 'results').replaceChildren();
    region(root, 'comparison').replaceChildren();
    region(root, 'results').removeAttribute('aria-busy');
    region(root, 'comparison').removeAttribute('aria-busy');
    root.querySelector('[data-similar-search]').disabled = state.suspended;
    root.querySelector('[data-similar-feedback]').textContent = '';
  }

  function revoke(status, scope) {
    for (const [root, state] of instances) {
      if (scope !== undefined && root.dataset.scope !== scope) continue;
      clear(root, state);
      root.querySelector('[data-similar-feedback]').textContent = status === 401 ? root.dataset.signIn : root.dataset.denied;
    }
  }

  function resolve(input) {
    try {
      return new URL(input instanceof Request ? input.url : String(input), location.href);
    } catch {
      return null;
    }
  }

  // Other components on this page (Processing, the scope picker) read with fetch, which htmx never observes.
  const nativeFetch = window.fetch;
  window.fetch = function (...args) {
    const pending = nativeFetch.apply(this, args);
    const url = resolve(args[0]);
    if (url?.origin !== location.origin) return pending;
    return pending.then(response => {
      if (response.status === 401 && instances.size) revoke(401);
      // Processing status requires scope.read for the Scope it names.
      if (response.status === 403 && url.pathname === '/dashboard/artifact-processing-status') {
        revoke(403, url.searchParams.get('scope'));
      }
      return response;
    });
  };

  async function request(root, state, kind, url, matches, render) {
    const controller = new AbortController();
    state[`${kind}Controller`]?.abort();
    state[`${kind}Controller`] = controller;
    const seq = ++state[`${kind}Seq`];
    const current = () => root.isConnected && !state.suspended && seq === state[`${kind}Seq`];
    const deadline = setTimeout(() => controller.abort(), DEADLINE_MS);
    try {
      const response = await nativeFetch.call(window, url, {credentials: 'same-origin', cache: 'no-store', signal: controller.signal});
      if (!current()) return;
      if (response.status === 401 || response.status === 403) {
        revoke(response.status);
        return;
      }
      const content = document.createElement('template');
      content.innerHTML = await response.text();
      if (!current()) return;
      const fragment = content.content.firstElementChild;
      if (!fragment || !matches(fragment.dataset)) throw new Error('foreign_fragment');
      render(content.content, fragment);
    } catch {
      if (!current()) return;
      render(null, null);
    } finally {
      clearTimeout(deadline);
    }
  }

  async function search(root, state) {
    clear(root, state);
    const results = region(root, 'results');
    const feedback = root.querySelector('[data-similar-feedback]');
    const button = root.querySelector('[data-similar-search]');
    feedback.textContent = root.dataset.searching;
    button.disabled = true;
    results.setAttribute('aria-busy', 'true');
    const seq = state.searchSeq + 1;
    await request(root, state, 'search', root.dataset.searchUrl, data => (
      data.scope === root.dataset.scope && data.artifact === root.dataset.artifact
        && data.revision === root.dataset.revision && 'similarResults' in data
    ), content => {
      results.replaceChildren(content || failure(root.dataset.failed, root.dataset.retry, 'data-similar-retry'));
      feedback.textContent = '';
    });
    if (root.isConnected && !state.suspended && seq === state.searchSeq) {
      button.disabled = false;
      results.removeAttribute('aria-busy');
    }
  }

  async function compare(root, state, artifact, revision, trigger) {
    const comparison = region(root, 'comparison');
    const results = region(root, 'results');
    const feedback = root.querySelector('[data-similar-feedback]');
    state.trigger = trigger;
    comparison.replaceChildren();
    feedback.textContent = root.dataset.comparing;
    results.querySelectorAll('[data-similar-compare]').forEach(button => { button.disabled = true; });
    comparison.setAttribute('aria-busy', 'true');
    const url = new URL(root.dataset.compareUrl, location.href);
    url.searchParams.set('right_artifact', artifact);
    url.searchParams.set('right_revision', revision);
    state.compareTarget = {artifact, revision};
    const seq = state.compareSeq + 1;
    await request(root, state, 'compare', url, data => (
      data.scope === root.dataset.scope && data.leftArtifact === root.dataset.artifact
        && data.leftRevision === root.dataset.revision && data.rightArtifact === artifact
        && data.rightRevision === revision && 'similarComparison' in data
    ), (content, fragment) => {
      comparison.replaceChildren(
        content || failure(root.dataset.compareFailed, root.dataset.retry, 'data-similar-compare-retry'),
      );
      feedback.textContent = '';
      fragment?.focus();
    });
    if (root.isConnected && !state.suspended && seq === state.compareSeq) {
      results.querySelectorAll('[data-similar-compare]').forEach(button => { button.disabled = false; });
      comparison.removeAttribute('aria-busy');
    }
  }

  function close(root, state) {
    state.compareController?.abort();
    state.compareSeq += 1;
    region(root, 'comparison').replaceChildren();
    region(root, 'comparison').removeAttribute('aria-busy');
    region(root, 'results').querySelectorAll('[data-similar-compare]').forEach(button => { button.disabled = false; });
    if (state.trigger?.isConnected) state.trigger.focus();
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        abort(state);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-similar-memories]').forEach(root => {
      if (instances.has(root)) return;
      const state = {
        searchController: null, compareController: null, searchSeq: 0, compareSeq: 0,
        suspended: false, navigation: null, trigger: null, compareTarget: null,
      };
      instances.set(root, state);
      root.addEventListener('click', event => {
        const target = event.target.closest('button');
        if (!target || !root.contains(target) || state.suspended) return;
        if (target.matches('[data-similar-search], [data-similar-retry]')) {
          void search(root, state);
        } else if (target.matches('[data-similar-compare]')) {
          void compare(root, state, target.dataset.rightArtifact, target.dataset.rightRevision, target);
        } else if (target.matches('[data-similar-compare-retry]') && state.compareTarget) {
          void compare(root, state, state.compareTarget.artifact, state.compareTarget.revision, state.trigger);
        } else if (target.matches('[data-similar-close]')) {
          close(root, state);
        }
      });
      region(root, 'comparison').addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !region(root, 'comparison').childElementCount) return;
        event.preventDefault();
        close(root, state);
      });
    });
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const changed = name => url.searchParams.has(name) && url.searchParams.get(name) !== root.dataset[name];
      if (
        url.pathname !== location.pathname || changed('scope')
        || url.searchParams.get('artifact') !== root.dataset.artifact
        || url.searchParams.get('revision') !== root.dataset.revision
      ) {
        state.suspended = true;
        state.navigation = event.detail.xhr;
        clear(root, state);
      }
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    if (event.detail.xhr.status === 401) revoke(401);
    // A navigation that ended without replacing this component leaves it usable but does not search again.
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended || state.navigation !== event.detail.xhr) continue;
      state.navigation = null;
      state.suspended = false;
      root.querySelector('[data-similar-search]').disabled = false;
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      abort(state);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) clear(root, state);
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
