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
  const pinnedTargets = new Map();

  function batchKey(root) {
    return `${root.dataset.scope || ''}::${root.dataset.family || ''}`;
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

  // Keep the pinned batch target and last observed reading across same-Scope HTMX swaps
  // (e.g. selecting another memory, searching, or switching state tabs).
  function batchTracker(root) {
    const field = name => root.querySelector(`[data-batch-${name}]`);
    const panel = field('progress');
    if (!panel) return;
    const key = batchKey(root);
    const start = field('start');
    const reset = field('reset');
    const cancel = field('cancel');
    const saved = pinnedTargets.get(key);
    let target = saved ? saved.target : null;
    let last = saved ? saved.last : null;
    let current = false;

    function render() {
      const active = target !== null;
      const positions = root.querySelector('[data-source-positions]');
      if (positions) positions.hidden = active;
      start.hidden = active;
      cancel.hidden = reset.hidden = panel.hidden = !active;
      start.disabled = reset.disabled = !current || root.hasAttribute('aria-busy');
      field('cursor').textContent = active && last ? last.cursor : '';
      field('target').textContent = active ? target : '';
      field('head').textContent = active && last ? last.head : '';
      field('last').hidden = !active || current || !last;
      field('complete').hidden = !active || !current || !last || last.cursor < target;
      field('pending').hidden = !active || !current || !last || last.cursor >= target;
      field('newer').hidden = !active || !current || !last || last.head <= target;
    }

    function track() {
      if (!current || !last || root.hasAttribute('aria-busy')) return;
      target = last.head;
      pinnedTargets.set(key, {target, last});
      render();
      reset.focus();
    }

    start.addEventListener('click', track);
    reset.addEventListener('click', track);
    cancel.addEventListener('click', () => {
      target = null;
      pinnedTargets.delete(key);
      render();
      (start.disabled ? root.querySelector('[data-processing-refresh]') : start).focus();
    });
    render();
    return {
      render,
      loading() {
        start.disabled = reset.disabled = true;
      },
      clear(dropPinned = true) {
        target = last = null;
        current = false;
        if (dropPinned) pinnedTargets.delete(key);
        render();
      },
      observe(snapshot) {
        const {sourceHead, sourceCursor} = snapshot?.dataset || {};
        current = false;
        if (/^\d+$/.test(sourceHead) && /^\d+$/.test(sourceCursor)) {
          // Server positions are integers and may exceed Number.MAX_SAFE_INTEGER.
          const cursor = BigInt(sourceCursor);
          const head = BigInt(sourceHead);
          if (cursor <= head && (!last || (cursor >= last.cursor && head >= last.head))) {
            last = {cursor, head};
            current = true;
            if (target !== null) pinnedTargets.set(key, {target, last});
          }
        }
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
    state.batch?.loading();
    const requestedAt = performance.now();
    const deadline = setTimeout(() => controller.abort(), 3500);
    try {
      const response = await fetch(root.dataset.url, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if ([401, 403, 404].includes(response.status)) {
        await closeDrawer(root);
        if (!root.isConnected || state.controller !== controller || state.suspended) return;
        state.batch?.clear();
        result.replaceChildren();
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
      controller.signal.throwIfAborted();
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
      state.batch?.observe(snapshot);
    } catch {
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      state.batch?.observe(null);
      feedback.textContent = root.dataset.error + (result.childElementCount ? ' ' + root.dataset.previous : '');
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.controller === controller && !state.suspended) {
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
        state.batch?.render();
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
      state.batch?.clear(false);
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    const status = event.detail.xhr?.status;
    if (status === 401 || status === 403) {
      pinnedTargets.clear();
      for (const [, state] of instances) state.batch?.clear(true);
    }
  });
  document.addEventListener('powercontext:access-lost', event => {
    const status = event.detail?.status;
    if (status === 401 || status === 403) {
      pinnedTargets.clear();
      for (const [, state] of instances) state.batch?.clear(true);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    // HTMX fires beforeHistorySave even on same-Scope #notes-browser swaps (note click, search, state tabs).
    // Clear only the DOM snapshot here; actual route/Scope/family changes, back/forward, access loss and cancel drop pinnedTargets.
    for (const [root, state] of instances) {
      state.suspended = true;
      state.batch?.clear(false);
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  });
  for (const eventName of ['htmx:historyCacheMiss', 'htmx:historyRestore']) {
    document.addEventListener(eventName, () => {
      pinnedTargets.clear();
      for (const [, state] of instances) state.batch?.clear(true);
    });
  }
  // Normal browser navigation can restore the live DOM from the back/forward cache.
  window.addEventListener('pagehide', () => {
    pinnedTargets.clear();
    for (const state of instances.values()) state.batch?.clear(true);
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) {
      if (state.batch && root.isConnected && !state.suspended) void load(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
