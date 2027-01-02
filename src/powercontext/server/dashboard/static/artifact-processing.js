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
  let batchTracker = null;

  function parsePosition(value) {
    if (typeof value !== 'string' || !/^\d+$/.test(value)) return null;
    const parsed = Number(value);
    return Number.isSafeInteger(parsed) ? parsed : null;
  }

  function readProgress(snapshot) {
    const {progressAvailability, sourceCursor, sourceHead} = snapshot.dataset;
    if (sourceCursor === undefined && sourceHead === undefined) return {kind: 'missing'};
    const cursor = parsePosition(sourceCursor);
    const head = parsePosition(sourceHead);
    if (progressAvailability !== 'available' || cursor === null || head === null || cursor > head) {
      return {kind: 'inconsistent'};
    }
    return {kind: 'valid', cursor, head};
  }

  function formatMessage(template, values) {
    return template.replace(/\{(cursor|target|head)\}/g, (_, key) => String(values[key]));
  }

  function isActiveTracker(root) {
    return Boolean(
      batchTracker
      && root.hasAttribute('data-batch-tracking')
      && batchTracker.scope === root.dataset.scope
      && batchTracker.family === root.dataset.family
    );
  }

  function renderTracker(root, state) {
    if (!root.hasAttribute('data-batch-tracking')) return;
    const startButton = root.querySelector('[data-batch-start]');
    const panel = root.querySelector('[data-batch-tracker]');
    if (!startButton || !panel) return;
    const cursorNode = panel.querySelector('[data-batch-cursor]');
    const targetNode = panel.querySelector('[data-batch-target]');
    const headNode = panel.querySelector('[data-batch-head]');
    const statusNode = panel.querySelector('[data-batch-status]');
    const retainedBadge = panel.querySelector('[data-batch-retained-badge]');
    if (!isActiveTracker(root)) {
      panel.hidden = true;
      delete panel.dataset.batchState;
      cursorNode.textContent = '';
      targetNode.textContent = '';
      headNode.textContent = '';
      statusNode.textContent = '';
      retainedBadge.hidden = true;
      startButton.hidden = false;
      startButton.disabled = state.suspended || !state.currentValid;
      return;
    }
    const {target, lastValid, retainedReason} = batchTracker;
    startButton.hidden = true;
    panel.hidden = false;
    cursorNode.textContent = String(lastValid.cursor);
    targetNode.textContent = String(target);
    headNode.textContent = String(lastValid.head);
    retainedBadge.hidden = !retainedReason;
    panel.querySelector('[data-batch-reset]').disabled = state.suspended;
    panel.querySelector('[data-batch-cancel]').disabled = state.suspended;
    if (retainedReason) {
      panel.dataset.batchState = 'retained';
      const key = retainedReason === 'missing'
        ? 'retainedMissing'
        : retainedReason === 'inconsistent'
          ? 'retainedInconsistent'
          : 'retainedRefresh';
      statusNode.textContent = panel.dataset[key];
      return;
    }
    const completed = lastValid.cursor >= target;
    panel.dataset.batchState = completed ? 'complete' : 'in-progress';
    const newer = lastValid.head > target;
    const key = completed
      ? (newer ? 'completeNewer' : 'complete')
      : (newer ? 'inProgressNewer' : 'inProgress');
    statusNode.textContent = formatMessage(panel.dataset[key], {
      cursor: lastValid.cursor,
      target,
      head: lastValid.head,
    });
  }

  function applyProgress(root, state, reading) {
    if (!root.hasAttribute('data-batch-tracking')) return;
    if (reading.kind === 'valid') {
      state.currentValid = {cursor: reading.cursor, head: reading.head};
      if (isActiveTracker(root)) {
        batchTracker.lastValid = {cursor: reading.cursor, head: reading.head};
        batchTracker.retainedReason = null;
      }
    } else {
      state.currentValid = null;
      if (isActiveTracker(root)) {
        batchTracker.retainedReason = reading.kind;
      }
    }
    renderTracker(root, state);
  }

  function markRefreshFailed(root, state) {
    if (!root.hasAttribute('data-batch-tracking')) return;
    state.currentValid = null;
    if (isActiveTracker(root)) {
      batchTracker.retainedReason = 'refresh';
    }
    renderTracker(root, state);
  }

  function clearAccessLost(root, state) {
    if (!root.hasAttribute('data-batch-tracking')) return;
    state.currentValid = null;
    if (isActiveTracker(root)) batchTracker = null;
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
        feedback.textContent = root.dataset.denied;
        clearAccessLost(root, state);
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
      const reading = readProgress(snapshot);
      result.replaceChildren(content.content);
      feedback.textContent = '';
      applyProgress(root, state, reading);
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
      markRefreshFailed(root, state);
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.controller === controller && !state.suspended) {
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
      }
    }
  }

  function bindBatchControls(root, state) {
    if (!root.hasAttribute('data-batch-tracking')) return;
    root.querySelector('[data-batch-start]')?.addEventListener('click', () => {
      if (state.suspended || !state.currentValid) return;
      const {cursor, head} = state.currentValid;
      batchTracker = {
        scope: root.dataset.scope,
        family: root.dataset.family,
        target: head,
        lastValid: {cursor, head},
        retainedReason: null,
      };
      renderTracker(root, state);
    });
    root.querySelector('[data-batch-reset]')?.addEventListener('click', () => {
      if (state.suspended || !isActiveTracker(root)) return;
      batchTracker.target = batchTracker.lastValid.head;
      renderTracker(root, state);
    });
    root.querySelector('[data-batch-cancel]')?.addEventListener('click', () => {
      if (!isActiveTracker(root)) return;
      batchTracker = null;
      renderTracker(root, state);
    });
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
    const activeBatchRoot = document.querySelector('[data-artifact-processing][data-batch-tracking]');
    if (
      batchTracker
      && (!activeBatchRoot
        || activeBatchRoot.dataset.scope !== batchTracker.scope
        || activeBatchRoot.dataset.family !== batchTracker.family)
    ) {
      batchTracker = null;
    }
    document.querySelectorAll('[data-artifact-processing]').forEach(root => {
      if (instances.has(root)) return;
      const state = {controller: null, timer: null, suspended: false, currentValid: null};
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      bindBatchControls(root, state);
      renderTracker(root, state);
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
        renderTracker(root, state);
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
      renderTracker(root, state);
      void load(root, state);
    }
  });
  function handleAccessLossEvent(event) {
    const status = event.detail?.status ?? event.detail?.xhr?.status;
    if (![401, 403, 404].includes(status)) return;
    const globalLoss = event.type === 'htmx:historyCacheMissLoadError' || event.type === 'dashboard:session-expired';
    for (const [root, state] of instances) {
      if (!globalLoss && !event.detail.target?.contains(root)) continue;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      state.navigation = null;
      state.suspended = false;
      void closeDrawer(root);
      root.querySelector('[data-processing-result]')?.replaceChildren();
      const feedback = root.querySelector('[data-processing-feedback]');
      if (feedback) feedback.textContent = root.dataset.denied;
      const refresh = root.querySelector('[data-processing-refresh]');
      if (refresh) refresh.disabled = false;
      root.removeAttribute('aria-busy');
      clearAccessLost(root, state);
    }
    if (globalLoss) batchTracker = null;
  }

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      void closeDrawer(root);
      instances.delete(root);
    }
  });
  document.addEventListener('htmx:beforeHistorySave', () => {
    // Cached pages must not restore an open drawer, tracked batch state, or a process-local execution claim.
    for (const [root, state] of instances) {
      state.suspended = true;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      void closeDrawer(root);
      root.querySelector('[data-processing-result]')?.replaceChildren();
      const panel = root.querySelector('[data-batch-tracker]');
      if (panel) panel.hidden = true;
    }
  });
  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const status = event.detail?.xhr?.status;
    if ([401, 403, 404].includes(status)) {
      handleAccessLossEvent(event);
      return;
    }
    // Non-access history restore failure left the current page mounted; resume reads and UI.
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended) continue;
      state.navigation = null;
      state.suspended = false;
      renderTracker(root, state);
      void load(root, state);
    }
  });
  document.addEventListener('dashboard:session-expired', handleAccessLossEvent);
  document.addEventListener('htmx:responseError', handleAccessLossEvent);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
