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
  let panel;
  let navigation;
  let pendingSkillRestore;

  function clear() {
    if (!panel) return;
    panel.controller?.abort();
    panel.root.querySelector('[data-files]').replaceChildren();
    panel.root.querySelector('[data-status]').textContent = '';
    panel = null;
  }

  function mount() {
    const root = document.querySelector('[data-skill-package]');
    if (!root?.dataset.url || root === panel?.root || navigation?.root === root) return;
    clear();
    const current = panel = {root};
    const files = root.querySelector('[data-files]');
    const status = root.querySelector('[data-status]');
    const retry = root.querySelector('[data-retry]');
    const url = new URL(root.dataset.url, location.href);
    const digest = url.searchParams.get('digest');
    const revision = url.searchParams.get('revision');

    async function load(archive = false) {
      if (panel !== current || current.controller) return;
      const controller = current.controller = new AbortController();
      const active = () => panel === current && root.isConnected && !controller.signal.aborted;
      retry.hidden = true;
      status.textContent = root.dataset.loading;
      const button = files.querySelector('[data-download]');
      if (button) button.disabled = true;
      let failure = root.dataset.failed;
      try {
        const target = new URL(url);
        if (archive) target.searchParams.set('download', '1');
        const response = await fetch(target, {
          signal: controller.signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        });
        if (!response.ok) {
          if ([401, 403].includes(response.status)) failure = root.dataset.denied;
          if (response.status === 404) failure = root.dataset.missing;
          if (response.status === 409) failure = root.dataset.invalid;
          throw new Error();
        }
        if (!archive) {
          const fragment = document.createElement('template');
          fragment.innerHTML = await response.text();
          if (!active()) return;
          const manifest = fragment.content.querySelector('[data-manifest]');
          if (!manifest || manifest.dataset.digest !== digest) throw new Error();
          files.replaceChildren(manifest);
          status.textContent = '';
          return;
        }

        const blob = await response.blob();
        if (!active()) return;
        const size = Number(files.querySelector('[data-manifest]').dataset.size);
        failure = root.dataset.invalid;
        if (blob.type !== 'application/zip' || !blob.size || blob.size !== size) throw new Error();
        // 服务端始终校验原始归档。支持 Web Crypto 时再核对浏览器实际收到的字节。
        if (crypto.subtle) {
          const hash = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer());
          const hex = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
          if (hex !== digest) throw new Error();
        }
        if (!active()) return;
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = 'skill-r' + revision + '.zip';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        status.textContent = root.dataset.saved;
      } catch {
        if (!active()) return;
        files.replaceChildren();
        status.textContent = failure;
        retry.hidden = false;
      } finally {
        if (button) button.disabled = false;
        current.controller = null;
      }
    }

    root.onclick = event => {
      if (event.target.closest('[data-retry]')) void load();
      if (event.target.closest('[data-download]')) void load(true);
    };
    void load();
  }

  function beginNavigation(root, xhr, readOnly) {
    const previous = navigation;
    navigation = {root, xhr, readOnly};
    clear();
    root.onclick = null;
    root.querySelector('[data-retry]').hidden = true;
    // 历史恢复不参与 hx-sync。先登记新请求，避免 abort 同步触发旧请求的失败处理。
    if (previous?.readOnly && previous.xhr !== xhr) previous.xhr.abort();
  }

  function finishNavigation(xhr) {
    if (navigation?.xhr !== xhr) return;
    const {root} = navigation;
    navigation = null;
    if (!root.isConnected) return;
    root.querySelector('[data-status]').textContent =
      [401, 403].includes(xhr.status) ? root.dataset.denied : root.dataset.failed;
    root.querySelector('[data-retry]').hidden = false;
    root.onclick = event => {
      if (!event.target.closest('[data-retry]')) return;
      if (root.dataset.url) mount();
      else location.reload();
    };
  }

  // 从列表返回详情时还没有面板，单独跟踪这次历史读取。只取消被替代的 Skill 请求。
  function cancelSkillRestore() {
    const xhr = pendingSkillRestore;
    pendingSkillRestore = null;
    xhr?.abort();
  }

  // 后退和前进不触发 beforeRequest。此时地址栏已经变化，旧面板不能再次请求旧版本。
  document.addEventListener('htmx:historyCacheMiss', event => {
    cancelSkillRestore();
    const root = document.querySelector('[data-skill-package]');
    const {xhr} = event.detail;
    if (!root) {
      if (location.pathname !== '/dashboard/skill') return;
      pendingSkillRestore = xhr;
      xhr.addEventListener('loadend', () => {
        if (pendingSkillRestore === xhr) pendingSkillRestore = null;
      }, {once: true});
      return;
    }
    delete root.dataset.url;
    beginNavigation(root, xhr, true);
    xhr.addEventListener('loadend', () => finishNavigation(xhr), {once: true});
  });

  // 导航开始时停止旧页面的传输。导航失败且原页面仍在时允许重新读取。
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.target?.id === 'workspace') cancelSkillRestore();
    const root = panel?.root || navigation?.root;
    if (!root || !event.detail.target?.contains(root)) return;
    const {xhr, requestConfig} = event.detail;
    beginNavigation(root, xhr, requestConfig.verb === 'get');
  });
  document.addEventListener('htmx:afterRequest', event => finishNavigation(event.detail.xhr));
  document.addEventListener('htmx:beforeCleanupElement', event => {
    if (panel && event.detail.elt.contains(panel.root)) clear();
    if (navigation && event.detail.elt.contains(navigation.root)) navigation = null;
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
  window.addEventListener('pagehide', () => { cancelSkillRestore(); navigation = null; clear(); });
  window.addEventListener('pageshow', mount);
})();
