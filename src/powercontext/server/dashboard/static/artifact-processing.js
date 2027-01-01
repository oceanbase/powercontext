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

  // The tracked batch only accepts a snapshot that publishes consistent positions for this panel.
  function positions(root) {
    const snapshot = root.querySelector('[data-processing-result] [data-processing-snapshot]');
    if (!snapshot) return null;
    const cursor = Number(snapshot.dataset.cursor);
    const head = Number(snapshot.dataset.head);
    if (!Number.isInteger(cursor) || !Number.isInteger(head) || head < cursor) return null;
    return {cursor, head};
  }

  function renderTracking(root, state) {
    const block = root.querySelector('[data-processing-tracking]');
    const track = root.querySelector('[data-processing-track]');
    if (!block || !track) return;
    track.hidden = Boolean(state.tracking);
    track.disabled = !positions(root);
    block.hidden = !state.tracking;
    if (!state.tracking) return;
    const reading = state.lastValid;
    block.querySelector('[data-processing-track-target]').textContent = state.tracking.target;
    block.querySelector('[data-processing-track-cursor]').textContent = reading.cursor;
    block.querySelector('[data-processing-track-head]').textContent = reading.head;
    block.querySelector('[data-processing-track-stale]').hidden = !state.tracking.stale;
    block.querySelector('[data-processing-track-status]').textContent = state.tracking.complete
      ? block.dataset.complete + (reading.head > state.tracking.target ? ' ' + block.dataset.newer : '')
      : block.dataset.pending;
  }

  function startTracking(root, state) {
    const reading = positions(root);
    if (!reading) return;
    state.lastValid = reading;
    // The target is the input head at the moment tracking starts; a cursor that has caught up completes immediately.
    state.tracking = {target: reading.head, complete: reading.cursor >= reading.head, stale: !state.fresh};
    renderTracking(root, state);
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
        feedback.textContent = root.dataset.denied;
        // Lost access clears the tracked batch together with the progress it was measured against.
        state.tracking = null;
        state.fresh = false;
        renderTracking(root, state);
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
      const reading = positions(root);
      state.fresh = Boolean(reading);
      if (reading) state.lastValid = reading;
      if (state.tracking) {
        // Only a fresh, consistent reading may complete the tracked batch; the target never moves by itself.
        state.tracking.stale = !reading;
        if (reading && reading.cursor >= state.tracking.target) state.tracking.complete = true;
      }
      renderTracking(root, state);
    } catch {
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      feedback.textContent = root.dataset.error + (result.childElementCount ? ' ' + root.dataset.previous : '');
      // A failed refresh retains the displayed readings as the last known result and never completes the batch.
      state.fresh = false;
      if (state.tracking) state.tracking.stale = true;
      renderTracking(root, state);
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
      const state = {controller: null, timer: null, suspended: false, tracking: null, lastValid: null, fresh: false};
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      root.querySelector('[data-processing-track]')?.addEventListener('click', () => startTracking(root, state));
      root.querySelector('[data-processing-track-reset]')?.addEventListener('click', () => {
        if (!state.tracking || !state.lastValid) return;
        // Reset re-baselines the target to the most recent valid head and re-judges completion from it.
        state.tracking = {
          target: state.lastValid.head,
          complete: state.lastValid.cursor >= state.lastValid.head,
          stale: state.tracking.stale,
        };
        renderTracking(root, state);
      });
      root.querySelector('[data-processing-track-cancel]')?.addEventListener('click', () => {
        state.tracking = null;
        renderTracking(root, state);
      });
      expire(root, state);
      void load(root, state);
    });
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
        const track = root.querySelector('[data-processing-track]');
        if (track) track.disabled = true;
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
    // Cached pages must not restore an open drawer, a process-local execution claim, or a tracked batch target.
    for (const [root, state] of instances) {
      state.suspended = true;
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      state.tracking = null;
      state.lastValid = null;
      state.fresh = false;
      root.querySelector('[data-processing-result]')?.replaceChildren();
      renderTracking(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
