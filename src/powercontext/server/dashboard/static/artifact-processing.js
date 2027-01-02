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
  const selections = new WeakMap();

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

  function sourcePositions(snapshot) {
    const {sourceCursor, sourceHead} = snapshot?.dataset || {};
    const position = /^(0|[1-9]\d*)$/;
    if (!position.test(sourceCursor) || !position.test(sourceHead)) return null;
    // 日志位置可能超过 JavaScript 的安全整数范围。
    const cursor = BigInt(sourceCursor);
    const head = BigInt(sourceHead);
    return cursor <= head ? {cursor, head} : null;
  }

  function batchTracker(root, saved) {
    const panel = root.querySelector('[data-processing-batch]');
    if (!panel) return null;
    const track = root.querySelector('[data-track-batch]');
    const cancel = root.querySelector('[data-cancel-batch]');
    const message = panel.querySelector('[data-batch-state]');
    let target = saved?.target ?? null;
    let last = saved?.last ?? null;
    let fresh = false;

    function render() {
      const active = target !== null;
      track.textContent = active ? track.dataset.reset : track.dataset.start;
      track.disabled = !fresh;
      cancel.hidden = panel.hidden = !active;
      panel.querySelector('[data-batch-cursor]').textContent = active ? last.cursor : '';
      panel.querySelector('[data-batch-target]').textContent = active ? target : '';
      panel.querySelector('[data-batch-head]').textContent = active ? last.head : '';
      panel.querySelector('[data-batch-newer]').hidden = !active || !fresh || last.head <= target;
      if (!active) message.textContent = '';
      else if (!fresh) message.textContent = message.dataset.stale;
      else message.textContent = last.cursor >= target ? message.dataset.complete : message.dataset.pending;
    }

    // 只有用户操作能固定目标。刷新完成后始终使用当前目标，避免恢复已取消的追踪。
    track.addEventListener('click', () => {
      target = last.head;
      render();
    });
    cancel.addEventListener('click', () => {
      target = null;
      render();
      (track.disabled ? root.querySelector('[data-processing-refresh]') : track).focus();
    });
    render();
    return {
      snapshot() {
        return target === null ? null : {target, last};
      },
      observe(snapshot) {
        const reading = sourcePositions(snapshot);
        fresh = reading !== null && (target === null || (reading.head >= last.head && reading.cursor >= last.cursor));
        if (fresh) last = reading;
        render();
      },
      clear() {
        target = last = null;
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
      }
    }
  }

  function mount(saved) {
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
      const same = saved && root.dataset.scope === saved.scope && root.dataset.family === saved.family;
      const state = {controller: null, timer: null, suspended: false, batch: batchTracker(root, same ? saved.batch : null)};
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      expire(root, state);
      void load(root, state);
    });
  }

  // 选择记忆会原地替换整个列表和处理面板。只把最后一次读数交给这次替换，不跨页面保存。
  document.addEventListener('htmx:beforeSwap', event => {
    const {target, xhr, shouldSwap} = event.detail;
    if (target?.id !== 'notes-browser' || !shouldSwap || xhr.status !== 200) return;
    for (const [root, state] of instances) {
      if (state.suspended || !target.contains(root)) continue;
      const batch = state.batch?.snapshot();
      if (batch) selections.set(xhr, {scope: root.dataset.scope, family: root.dataset.family, batch});
    }
  });
  document.addEventListener('htmx:afterSwap', event => {
    const {xhr} = event.detail;
    if (!selections.has(xhr)) return;
    mount(selections.get(xhr));
    selections.delete(xhr);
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
    const {xhr, target} = event.detail;
    if ([401, 403].includes(xhr.status)) {
      for (const [root, state] of instances) {
        if (target?.contains(root)) state.batch?.clear();
      }
    }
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
  function suspendForHistory(event) {
    // Cached pages must not restore an open drawer or a process-local execution claim.
    for (const [root, state] of instances) {
      if (event.type === 'pagehide' && !state.batch) continue;
      state.suspended = true;
      state.batch?.clear();
      state.controller?.abort();
      clearTimeout(state.timer);
      void closeDrawer(root);
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  }
  document.addEventListener('htmx:beforeHistorySave', suspendForHistory);
  window.addEventListener('pagehide', suspendForHistory);
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.batch) continue;
      state.suspended = false;
      void load(root, state);
    }
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
