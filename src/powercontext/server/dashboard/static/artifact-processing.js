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
  const closing = new WeakMap();
  const deniedStatuses = [401, 403, 404];
  // Selecting a memory replaces the whole panel. Keep one batch for the current Scope and family.
  let pageBatch = null;

  function closeDrawer(root) {
    const drawer = root.querySelector('[data-processing-drawer]');
    if (drawer && closing.has(drawer)) return closing.get(drawer);
    const instance = drawer && tabler.Offcanvas.getInstance(drawer);
    if (!instance) return Promise.resolve();
    if (!drawer.hasAttribute('aria-modal')) {
      instance.dispose();
      return Promise.resolve();
    }
    const closed = new Promise(resolve => {
      drawer.addEventListener('hidden.bs.offcanvas', () => {
        instance.dispose();
        closing.delete(drawer);
        resolve();
      }, {once: true});
      instance.hide();
    });
    closing.set(drawer, closed);
    return closed;
  }

  function expire(root, state, expiresAt = 0) {
    clearTimeout(state.timer);
    const snapshot = root.querySelector('[data-processing-snapshot]');
    if (!snapshot?.dataset.expires) return;
    const remaining = expiresAt - performance.now();
    if (remaining > 0) {
      state.timer = setTimeout(() => expire(root, state, expiresAt), remaining);
      return;
    }
    root.querySelectorAll('[data-processing-executor]').forEach(node => {
      node.textContent = root.dataset.stale;
    });
  }

  function batchTracker(root) {
    const track = root.querySelector('[data-processing-track]');
    if (!track) return;
    const cancel = root.querySelector('[data-processing-cancel]');
    const batch = root.querySelector('[data-processing-batch]');
    const status = batch.querySelector('[data-batch-status]');
    const {scope, family} = root.dataset;
    if (!pageBatch || pageBatch.scope !== scope || pageBatch.family !== family) {
      pageBatch = {scope, family, positions: null, target: null};
    }
    const progress = pageBatch;
    let fresh = false;

    function render(target = progress.target) {
      const {positions} = progress;
      const tracking = target !== null;
      track.textContent = tracking ? track.dataset.reset : track.dataset.start;
      track.disabled = !fresh;
      batch.hidden = cancel.hidden = !tracking;
      const summary = root.querySelector('[data-cursor] [data-processing-positions]');
      if (summary) summary.hidden = tracking;
      batch.querySelector('[data-batch-cursor]').textContent = tracking ? positions.cursor : '';
      batch.querySelector('[data-batch-target]').textContent = target ?? '';
      batch.querySelector('[data-batch-head]').textContent = tracking ? positions.head : '';
      batch.querySelector('[data-batch-newer]').hidden = !tracking || !fresh || positions.head <= target;
      if (!tracking) status.textContent = '';
      else if (!fresh) status.textContent = status.dataset.stale;
      else status.textContent = positions.cursor >= target ? status.dataset.complete : status.dataset.pending;
    }

    track.addEventListener('click', () => {
      progress.target = progress.positions.head;
      render();
    });
    cancel.addEventListener('click', () => {
      progress.target = null;
      render();
      (fresh ? track : root.querySelector('[data-processing-refresh]')).focus();
    });

    return {
      observe(snapshot) {
        const {cursor, head} = snapshot?.dataset ?? {};
        // Compare exact journal positions, including those beyond Number.MAX_SAFE_INTEGER.
        fresh = /^\d+$/.test(cursor) && /^\d+$/.test(head) && BigInt(cursor) <= BigInt(head);
        if (fresh) progress.positions = {cursor: BigInt(cursor), head: BigInt(head)};
        render();
      },
      hideForHistory() {
        fresh = false;
        render(null);
      },
      clear() {
        progress.positions = progress.target = null;
        fresh = false;
        render();
      },
    };
  }

  async function load(root, state) {
    state.controller?.abort();
    const controller = new AbortController();
    state.controller = controller;
    const feedback = root.querySelector('[data-processing-feedback]');
    const result = root.querySelector('[data-processing-result]');
    const refresh = root.querySelector('[data-processing-refresh]');
    refresh.disabled = true;
    root.setAttribute('aria-busy', 'true');
    const requestedAt = performance.now();
    const deadline = setTimeout(() => controller.abort(), 3500);
    try {
      const response = await fetch(root.dataset.url, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (deniedStatuses.includes(response.status)) {
        await closeDrawer(root);
        if (!root.isConnected || state.controller !== controller || state.suspended) return;
        result.replaceChildren();
        state.batch?.clear();
        feedback.textContent = root.dataset.denied;
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      const content = document.createElement('template');
      content.innerHTML = await response.text();
      const snapshot = content.content.querySelector('[data-processing-snapshot]');
      if (!snapshot || snapshot.dataset.scope !== root.dataset.scope || snapshot.dataset.family !== root.dataset.family) {
        throw new Error('foreign_snapshot');
      }
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      await closeDrawer(root);
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      result.replaceChildren(content.content);
      state.batch?.observe(snapshot);
      feedback.textContent = '';
      const button = root.querySelector('[data-processing-details]');
      const drawer = root.querySelector('[data-processing-drawer]');
      button.addEventListener('click', () => {
        button.setAttribute('aria-expanded', 'true');
        tabler.Offcanvas.getOrCreateInstance(drawer).show();
      });
      drawer.addEventListener('hidden.bs.offcanvas', () => {
        button.setAttribute('aria-expanded', 'false');
        if (button.isConnected && !state.suspended) button.focus();
      });
      // Using request start conservatively includes time spent fetching and rendering the snapshot.
      const lifetime = Date.parse(snapshot.dataset.expires) - Date.parse(snapshot.dataset.queried);
      expire(root, state, requestedAt + lifetime);
    } catch {
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      state.batch?.observe();
      feedback.textContent = root.dataset.error + (result.childElementCount ? ' ' + root.dataset.previous : '');
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.controller === controller && !state.suspended) {
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
      }
    }
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        state.controller?.abort();
        clearTimeout(state.timer);
        void closeDrawer(root);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-artifact-processing]').forEach(root => {
      if (instances.has(root)) return;
      const state = {controller: null, timer: null, suspended: false, batch: batchTracker(root)};
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      expire(root, state);
      void load(root, state);
    });
    // History restores can leave Memories without going through htmx:beforeRequest.
    if (![...instances.values()].some(state => state.batch)) pageBatch = null;
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const scope = url.searchParams.get('scope');
      const family = url.pathname === '/dashboard/methods' ? url.searchParams.get('kind') || 'experience' : null;
      const scopeChanged = url.searchParams.has('scope') && scope !== root.dataset.scope;
      if (url.pathname !== location.pathname || scopeChanged || (family && family !== root.dataset.family)) {
        state.suspended = true;
        state.batch?.clear();
        root.querySelector('[data-processing-refresh]').disabled = true;
        const navigation = event.detail.xhr;
        state.navigation = navigation;
        state.controller?.abort();
        void closeDrawer(root).then(() => {
          if (state.suspended && state.navigation === navigation) {
            root.querySelector('[data-processing-result]')?.replaceChildren();
          }
        });
      }
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    const {xhr} = event.detail;
    // If navigation ended without replacing this component (error, disconnect, 204, or cancelled swap), resume reads.
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended || state.navigation !== xhr) continue;
      state.navigation = null;
      state.suspended = false;
      void load(root, state);
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    // Cached pages must not restore an open drawer or a process-local execution claim.
    for (const [root, state] of instances) {
      state.suspended = true;
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      state.batch?.hideForHistory();
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  });
  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    // A denied history restore leaves the suspended panel in place without a new status read.
    if (!deniedStatuses.includes(event.detail.xhr.status)) return;
    for (const state of instances.values()) {
      if (state.suspended) state.batch?.clear();
    }
  });
  window.addEventListener('pagehide', () => {
    for (const state of instances.values()) state.batch?.clear();
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) {
      if (state.batch && root.isConnected) void load(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
