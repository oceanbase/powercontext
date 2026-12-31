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
  // Holds a tracked batch only while HTMX replaces the panel within the same page, Scope and family.
  let carried = null;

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

  // The target is the input position the user fixed; it lives only in this document.
  function newBatch() {
    return {target: null, complete: false, positions: null, current: false};
  }

  function readPositions(snapshot) {
    const {cursor, head} = snapshot.dataset;
    if (!/^\d+$/.test(cursor) || !/^\d+$/.test(head)) return null;
    // Number would round positions above 2^53, so compare exact integers.
    const positions = {cursor: BigInt(cursor), head: BigInt(head)};
    return positions.cursor <= positions.head ? positions : null;
  }

  function renderBatch(root, state) {
    const panel = root.querySelector('[data-processing-batch]');
    if (!panel) return;
    const {target, complete, positions, current} = state.batch;
    const tracking = target !== null && !state.suspended;
    const track = root.querySelector('[data-processing-track]');
    track.hidden = tracking;
    track.disabled = !current || state.suspended;
    panel.hidden = !tracking;
    const show = (name, value) => { panel.querySelector(`[data-batch-${name}]`).textContent = tracking ? value : ''; };
    show('cursor', positions?.cursor);
    show('target', target);
    show('head', positions?.head);
    show('retained', current ? '' : panel.dataset.retained);
    show('newer', positions?.head > target ? panel.dataset.newer : '');
    show('state', complete ? panel.dataset.complete : current ? panel.dataset.pending : panel.dataset.unconfirmed);
  }

  function observeBatch(root, state, snapshot) {
    const batch = state.batch;
    const positions = snapshot ? readPositions(snapshot) : null;
    batch.current = positions !== null;
    if (positions) {
      batch.positions = positions;
      batch.complete = batch.target !== null && positions.cursor >= batch.target;
    }
    renderBatch(root, state);
  }

  function clearBatch(root, state) {
    state.batch = newBatch();
    renderBatch(root, state);
  }

  function mountBatch(root, state) {
    if (!root.querySelector('[data-processing-batch]')) return;
    const track = root.querySelector('[data-processing-track]');
    const reset = root.querySelector('[data-batch-reset]');
    const fixTarget = () => {
      const batch = state.batch;
      batch.target = batch.positions.head;
      // Positions retained after a failed read can move the target, but cannot establish completion.
      batch.complete = batch.current && batch.positions.cursor >= batch.target;
      renderBatch(root, state);
    };
    track.addEventListener('click', () => {
      fixTarget();
      reset.focus();
    });
    reset.addEventListener('click', fixTarget);
    root.querySelector('[data-batch-cancel]').addEventListener('click', () => {
      state.batch.target = null;
      state.batch.complete = false;
      renderBatch(root, state);
      (track.disabled ? root.querySelector('[data-processing-refresh]') : track).focus();
    });
    renderBatch(root, state);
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
      if ([401, 403, 404].includes(response.status)) {
        await closeDrawer(root);
        if (!root.isConnected || state.controller !== controller || state.suspended) return;
        result.replaceChildren();
        clearBatch(root, state);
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
      observeBatch(root, state, snapshot);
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
      observeBatch(root, state, null);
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
      const state = {controller: null, timer: null, suspended: false};
      const kept = carried?.scope === root.dataset.scope && carried.family === root.dataset.family;
      state.batch = kept ? carried.batch : newBatch();
      instances.set(root, state);
      mountBatch(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      expire(root, state);
      void load(root, state);
    });
    carried = null;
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
        root.querySelector('[data-processing-refresh]').disabled = true;
        renderBatch(root, state);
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
      // The user is still on this page and Scope, so the fixed target remains valid.
      renderBatch(root, state);
      void load(root, state);
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      // A pending navigation means the user is leaving; other swaps, such as selecting a memory, keep the batch.
      if (!state.navigation && state.batch.target !== null) {
        carried = {scope: root.dataset.scope, family: root.dataset.family, batch: state.batch};
      }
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
      root.querySelector('[data-processing-result]')?.replaceChildren();
      renderBatch(root, state);
    }
  });
  window.addEventListener('pagehide', () => {
    // The browser may keep this document in its back/forward cache after the user leaves.
    for (const [root, state] of instances) clearBatch(root, state);
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) {
      if (root.isConnected && !state.suspended && root.querySelector('[data-processing-batch]')) void load(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
