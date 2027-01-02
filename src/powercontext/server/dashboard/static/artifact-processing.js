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
  const swapTargets = new WeakMap();
  const nonNegativeInt = /^\d+$/;

  function parsePosition(raw) {
    if (typeof raw !== 'string' || !nonNegativeInt.test(raw)) return null;
    const value = Number(raw);
    return Number.isSafeInteger(value) ? value : null;
  }

  function readProgress(snapshot) {
    if (!snapshot || snapshot.dataset.progressAvailability !== 'available') return null;
    const cursor = parsePosition(snapshot.dataset.sourceCursor);
    const head = parsePosition(snapshot.dataset.sourceHead);
    if (cursor === null || head === null || cursor > head) return null;
    return {cursor, head};
  }

  function resetTracking(state) {
    state.tracking = {target: null, lastValid: null, stale: false, completed: false};
  }

  function renderTracker(root, state) {
    const tracker = root.querySelector('[data-batch-tracker]');
    if (!tracker) return;
    const trackButton = tracker.querySelector('[data-batch-track]');
    const resetButton = tracker.querySelector('[data-batch-reset]');
    const cancelButton = tracker.querySelector('[data-batch-cancel]');
    const statusBox = tracker.querySelector('[data-batch-status]');
    const {target, lastValid, stale, completed} = state.tracking;
    const active = target !== null;

    trackButton.disabled = active || stale || lastValid === null;
    trackButton.hidden = active;
    resetButton.hidden = !active;
    resetButton.disabled = !active || stale || lastValid === null;
    cancelButton.hidden = !active;
    statusBox.hidden = !active;
    if (!active) {
      for (const field of ['cursor', 'target', 'head', 'state', 'last-known']) {
        tracker.querySelector(`[data-batch-${field}]`).textContent = '';
      }
      return;
    }

    tracker.querySelector('[data-batch-cursor]').textContent = lastValid ? String(lastValid.cursor) : '—';
    tracker.querySelector('[data-batch-target]').textContent = String(target);
    tracker.querySelector('[data-batch-head]').textContent = lastValid ? String(lastValid.head) : '—';

    const stateNode = tracker.querySelector('[data-batch-state]');
    if (completed) {
      const hasNewer = lastValid !== null && lastValid.head > target;
      stateNode.textContent = hasNewer ? tracker.dataset.stateCompleteNewer : tracker.dataset.stateComplete;
    } else {
      stateNode.textContent = tracker.dataset.stateTracking;
    }

    const lastKnownNode = tracker.querySelector('[data-batch-last-known]');
    lastKnownNode.hidden = !stale;
    lastKnownNode.textContent = stale ? tracker.dataset.stateLastKnown : '';
  }

  function applySnapshotProgress(state, snapshot) {
    const progress = readProgress(snapshot);
    if (!progress) {
      if (state.tracking.target !== null) {
        state.tracking.stale = true;
      } else {
        state.tracking.lastValid = null;
      }
      return;
    }
    state.tracking.lastValid = progress;
    state.tracking.stale = false;
    if (state.tracking.target !== null) {
      state.tracking.completed = progress.cursor >= state.tracking.target;
    }
  }

  function bindTracker(root, state) {
    const tracker = root.querySelector('[data-batch-tracker]');
    if (!tracker) return;
    tracker.querySelector('[data-batch-track]').addEventListener('click', () => {
      if (state.tracking.target !== null || state.tracking.stale || !state.tracking.lastValid) return;
      const {cursor, head} = state.tracking.lastValid;
      state.tracking.target = head;
      state.tracking.stale = false;
      state.tracking.completed = cursor >= head;
      renderTracker(root, state);
    });
    tracker.querySelector('[data-batch-reset]').addEventListener('click', () => {
      if (state.tracking.target === null || state.tracking.stale || !state.tracking.lastValid) return;
      const {cursor, head} = state.tracking.lastValid;
      state.tracking.target = head;
      state.tracking.completed = cursor >= head;
      renderTracker(root, state);
    });
    tracker.querySelector('[data-batch-cancel]').addEventListener('click', () => {
      state.tracking.target = null;
      state.tracking.completed = false;
      renderTracker(root, state);
    });
    renderTracker(root, state);
  }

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
        resetTracking(state);
        renderTracker(root, state);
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
      applySnapshotProgress(state, snapshot);
      renderTracker(root, state);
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
      state.tracking.stale = true;
      renderTracker(root, state);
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
        resetTracking(state);
        void closeDrawer(root);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-artifact-processing]').forEach(root => {
      if (instances.has(root)) return;
      const state = {
        controller: null,
        timer: null,
        suspended: false,
        navigation: null,
        tracking: {target: null, lastValid: null, stale: false, completed: false},
      };
      instances.set(root, state);
      bindTracker(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      expire(root, state);
      void load(root, state);
    });
  }

  // Scope discovery can report an expired session without replacing the workspace.
  document.addEventListener('powercontext:access-denied', () => {
    for (const [root, state] of instances) {
      if (!root.isConnected || state.suspended) continue;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      resetTracking(state);
      renderTracker(root, state);
      root.querySelector('[data-processing-feedback]').textContent = root.dataset.denied;
      const refresh = root.querySelector('[data-processing-refresh]');
      refresh.disabled = true;
      void closeDrawer(root).then(() => {
        if (!root.isConnected || state.suspended || state.controller) return;
        root.querySelector('[data-processing-result]').replaceChildren();
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
      });
    }
  });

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
        resetTracking(state);
        renderTracker(root, state);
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
  // Selection swaps the notes browser, while search and filters swap the workspace.
  // Carry only the fixed target through this request, never progress or completion.
  document.addEventListener('htmx:beforeSwap', event => {
    const {target, xhr, shouldSwap} = event.detail;
    if (!shouldSwap || !xhr || !['notes-browser', 'workspace'].includes(target?.id)) return;
    if ([401, 403, 404].includes(xhr.status)) return;
    for (const [root, state] of instances) {
      if (state.suspended || state.tracking.target === null || !target.contains(root)) continue;
      const {scope, family} = root.dataset;
      swapTargets.set(xhr, {scope, family, container: target.id, target: state.tracking.target});
      break;
    }
  });
  document.addEventListener('htmx:afterSwap', event => {
    const {xhr, elt} = event.detail;
    const saved = swapTargets.get(xhr);
    if (!saved || elt?.id !== saved.container) return;
    swapTargets.delete(xhr);
    mount();
    for (const [root, state] of instances) {
      if (!elt.contains(root) || root.dataset.scope !== saved.scope || root.dataset.family !== saved.family) continue;
      state.tracking.target = saved.target;
      renderTracker(root, state);
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      state.controller?.abort();
      clearTimeout(state.timer);
      resetTracking(state);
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
      resetTracking(state);
      renderTracker(root, state);
      void closeDrawer(root);
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
