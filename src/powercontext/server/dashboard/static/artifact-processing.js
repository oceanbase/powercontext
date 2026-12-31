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

  // The fixed target lives only in this page's memory; refreshed positions never move it.
  function renderTracking(root, state) {
    const tracker = root.querySelector('[data-processing-tracker]');
    if (!tracker) return;
    const part = name => tracker.querySelector(`[data-track="${name}"]`);
    const {reading, tracking} = state;
    part('start').hidden = Boolean(tracking);
    part('start').disabled = !reading || root.hasAttribute('aria-busy');
    part('reset').hidden = part('cancel').hidden = part('result').hidden = !tracking;
    part('cursor').textContent = tracking?.cursor ?? '';
    part('target').textContent = tracking?.target ?? '';
    part('head').textContent = tracking?.head ?? '';
    if (!tracking) return;
    const complete = tracking.cursor >= tracking.target;
    part('last-known').hidden = Boolean(reading);
    part('pending').hidden = complete;
    part('complete').hidden = !complete;
    part('newer').hidden = !complete || tracking.head <= tracking.target;
  }

  function clearTracking(root, state) {
    state.reading = state.tracking = null;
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
    renderTracking(root, state);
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
        clearTracking(root, state);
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
      feedback.textContent = '';
      const {sourceCursor, sourceHead} = snapshot.dataset;
      state.reading = sourceHead === undefined ? null : {cursor: Number(sourceCursor), head: Number(sourceHead)};
      if (state.tracking && state.reading) Object.assign(state.tracking, state.reading);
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
      feedback.textContent = root.dataset.error + (result.childElementCount ? ' ' + root.dataset.previous : '');
      state.reading = null;
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.controller === controller && !state.suspended) {
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
        renderTracking(root, state);
        // Cancel may hide the focused button while Refresh is busy; restore focus once it settles.
        if (state.refocus && document.activeElement === document.body) {
          const start = root.querySelector('[data-track="start"]');
          (start.disabled ? refresh : start).focus();
        }
        state.refocus = false;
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
      const kept = carried?.scope === root.dataset.scope && carried.family === root.dataset.family ? carried : null;
      const state = {controller: null, timer: null, suspended: false};
      state.reading = kept?.reading ?? null;
      state.tracking = kept?.tracking ?? null;
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      root.querySelector('[data-processing-tracker]')?.addEventListener('click', event => {
        const action = event.target.closest('button[data-track]')?.dataset.track;
        if (action === 'start') state.tracking = {...state.reading, target: state.reading.head};
        else if (action === 'reset') state.tracking.target = state.tracking.head;
        else if (action === 'cancel') state.tracking = null;
        else return;
        renderTracking(root, state);
        const start = root.querySelector('[data-track="start"]');
        const refresh = root.querySelector('[data-processing-refresh]');
        if (action === 'start') root.querySelector('[data-track="cancel"]').focus();
        else if (action === 'cancel' && refresh.disabled) state.refocus = true;
        else if (action === 'cancel') (start.disabled ? refresh : start).focus();
      });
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
        clearTracking(root, state);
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
      // Transfer the target only when HTMX actually replaces the panel.
      if (state.tracking) {
        const {scope, family} = root.dataset;
        carried = {scope, family, reading: state.reading, tracking: state.tracking};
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
      state.controller = null;
      clearTimeout(state.timer);
      void closeDrawer(root);
      root.removeAttribute('aria-busy');
      root.querySelector('[data-processing-refresh]').disabled = true;
      root.querySelector('[data-processing-result]')?.replaceChildren();
      renderTracking(root, {});
    }
  });
  document.addEventListener('htmx:historyCacheMiss', event => {
    // History requests skip htmx:afterRequest, including on disconnect.
    const {xhr} = event.detail;
    for (const [root, state] of instances) {
      state.navigation = xhr;
      xhr.addEventListener('loadend', () => {
        if (!root.isConnected || state.navigation !== xhr) return;
        state.navigation = null;
        state.suspended = false;
        state.reading = null;
        const denied = deniedStatuses.includes(xhr.status);
        if (denied) state.tracking = null;
        root.querySelector('[data-processing-feedback]').textContent = denied ? root.dataset.denied : root.dataset.error;
        root.querySelector('[data-processing-refresh]').disabled = false;
        renderTracking(root, state);
      });
    }
  });
  window.addEventListener('pagehide', () => {
    carried = null;
    for (const [root, state] of instances) clearTracking(root, state);
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
