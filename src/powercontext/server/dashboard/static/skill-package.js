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
  'use strict';

  const SHA256_K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);

  function sha256HexPure(bytes) {
    const bitLen = bytes.length * 8;
    const paddedLen = ((bytes.length + 9 + 63) & ~63);
    const padded = new Uint8Array(paddedLen);
    padded.set(bytes);
    padded[bytes.length] = 0x80;
    const view = new DataView(padded.buffer);
    view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
    view.setUint32(paddedLen - 4, bitLen >>> 0, false);

    let h0 = 0x6a09e667;
    let h1 = 0xbb67ae85;
    let h2 = 0x3c6ef372;
    let h3 = 0xa54ff53a;
    let h4 = 0x510e527f;
    let h5 = 0x9b05688c;
    let h6 = 0x1f83d9ab;
    let h7 = 0x5be0cd19;
    const w = new Uint32Array(64);

    for (let offset = 0; offset < paddedLen; offset += 64) {
      for (let i = 0; i < 16; i++) {
        w[i] = view.getUint32(offset + i * 4, false);
      }
      for (let i = 16; i < 64; i++) {
        const s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
        const s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
      for (let i = 0; i < 64; i++) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        const ch = (e & f) ^ (~e & g);
        const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const temp2 = (S0 + maj) >>> 0;
        h = g; g = f; f = e; e = (d + temp1) >>> 0;
        d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
      }
      h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
      h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
    }

    return [h0, h1, h2, h3, h4, h5, h6, h7]
      .map(word => word.toString(16).padStart(8, '0'))
      .join('');
  }

  async function sha256Hex(buffer) {
    // Web Crypto is unavailable on non-loopback HTTP origins behind a private network boundary.
    if (globalThis.crypto && globalThis.crypto.subtle && typeof globalThis.crypto.subtle.digest === 'function') {
      const digest = await globalThis.crypto.subtle.digest('SHA-256', buffer);
      return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    }
    return sha256HexPure(new Uint8Array(buffer));
  }

  function formatBytes(size) {
    const value = Number(size);
    if (!Number.isFinite(value) || value < 0) return '0 B';
    const exact = value.toLocaleString('en-US') + ' B';
    if (value < 1024) return exact;
    if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB (${exact})`;
    return `${(value / (1024 * 1024)).toFixed(2)} MB (${exact})`;
  }

  function parseFilename(contentDisposition, fallbackName) {
    if (typeof contentDisposition === 'string') {
      const match = contentDisposition.match(/filename="([^"]+)"/i);
      if (match && match[1]) return match[1];
    }
    return fallbackName;
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {sha256Hex, sha256HexPure, formatBytes, parseFilename};
  }
  if (typeof document === 'undefined') return;

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function showStatus(state, message, tone, action) {
    const {statusEl, labels} = state;
    statusEl.replaceChildren();
    statusEl.hidden = !message;
    if (!message) return;
    statusEl.className = tone ? `mt-3 alert alert-${tone} mb-0` : 'mt-3 text-secondary small';
    statusEl.append(element('span', '', message));
    if (!action) return;
    if (action === 'retry') {
      const button = element('button', 'btn btn-sm ms-2', labels.labelReload);
      button.type = 'button';
      button.setAttribute('data-package-retry', '');
      button.addEventListener('click', () => loadPackage(state, state.revision));
      statusEl.append(button);
    } else {
      const link = element('a', 'btn btn-sm ms-2', action === 'signIn' ? labels.labelSignIn : labels.labelReloadPage);
      link.setAttribute('hx-boost', 'false');
      link.href = location.href;
      statusEl.append(link);
    }
  }

  function disableDownload(link) {
    link.removeAttribute('href');
    link.setAttribute('aria-disabled', 'true');
    link.classList.add('disabled');
  }

  function clearFiles(state) {
    state.manifest = null;
    state.filesEl.replaceChildren();
    state.summaryEl.replaceChildren();
    state.summaryEl.hidden = true;
    state.emptyEl.hidden = true;
    state.downloadEl.hidden = true;
    disableDownload(state.downloadEl);
  }

  function packageUrl(state, path) {
    const url = new URL(path, location.href);
    url.searchParams.set('scope', state.labels.scope);
    url.searchParams.set('artifact', state.labels.artifact);
    url.searchParams.set('revision', String(state.revision));
    return url.toString();
  }

  function categoryBadge(labels, category) {
    if (category === 'instructions') return element('span', 'badge bg-blue-lt', labels.labelCatInstructions);
    if (category === 'reference') return element('span', 'badge bg-azure-lt', labels.labelCatReference);
    if (category === 'script') return element('span', 'badge bg-orange-lt', labels.labelCatScript);
    return element('span', 'badge bg-secondary-lt', labels.labelCatOther);
  }

  function renderGroup(labels, group) {
    const section = element('div', 'skill-package-group mb-3');
    section.dataset.packageDir = group.directory;
    const title = group.directory === '.' ? labels.labelRootDir : `${group.directory}/`;
    const wrap = element('div', 'table-responsive');
    const table = element('table', 'table table-sm table-vcenter mb-0');
    const head = element('thead');
    const headings = element('tr');
    for (const label of [labels.labelColPath, labels.labelColKind, labels.labelColExecutable, labels.labelColSize]) {
      headings.append(element('th', '', label));
    }
    head.append(headings);
    const body = element('tbody');
    for (const file of group.files) {
      const row = element('tr');
      row.dataset.filePath = file.path;
      row.dataset.fileCategory = file.category;
      row.dataset.fileExecutable = String(file.executable);
      const executable = file.executable
        ? element('span', 'badge bg-yellow-lt', labels.labelExecutableYes)
        : element('span', 'badge bg-secondary-lt', labels.labelExecutableNo);
      for (const content of [element('code', '', file.path), categoryBadge(labels, file.category), executable]) {
        const cell = element('td');
        cell.append(content);
        row.append(cell);
      }
      const size = element('td', 'text-nowrap', formatBytes(file.size));
      size.dataset.fileSize = String(file.size);
      row.append(size);
      body.append(row);
    }
    table.append(head, body);
    wrap.append(table);
    section.append(element('h3', 'h5 mb-2 text-secondary', title), wrap);
    return section;
  }

  function renderManifest(state, manifest) {
    const {labels, summaryEl, downloadEl} = state;
    const pkg = manifest.package;
    const metrics = [
      [labels.labelRevision, manifest.revision],
      [labels.labelFileCount, pkg.file_count],
      [labels.labelArchiveSize, formatBytes(pkg.archive_size)],
      [labels.labelUnpackedSize, formatBytes(pkg.uncompressed_size)],
    ];
    for (const [label, value] of metrics) {
      const item = element('div', 'skill-package-metric');
      item.append(element('span', 'text-secondary small d-block', label), element('strong', '', value));
      summaryEl.append(item);
    }
    summaryEl.hidden = false;
    state.filesEl.replaceChildren(...manifest.groups.map(group => renderGroup(labels, group)));
    downloadEl.hidden = false;
    downloadEl.removeAttribute('aria-disabled');
    downloadEl.classList.remove('disabled');
    downloadEl.dataset.revision = String(state.revision);
    downloadEl.dataset.filename = manifest.filename;
    downloadEl.href = packageUrl(state, labels.downloadUrl);
    state.manifest = manifest;
  }

  function saveArchive(buffer, filename) {
    const objectUrl = URL.createObjectURL(new Blob([buffer], {type: 'application/zip'}));
    const link = element('a');
    link.href = objectUrl;
    link.download = filename;
    link.rel = 'noopener';
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  }

  function showInstructions(state) {
    clearFiles(state);
    showStatus(state);
    state.emptyEl.textContent = state.labels.labelInstructionOnly;
    state.emptyEl.hidden = false;
  }

  function isCurrent(state, controller) {
    return state.root.isConnected && state.controller === controller && !controller.signal.aborted;
  }

  async function readPackage(state, controller, download) {
    const {labels} = state;
    const path = download ? labels.downloadUrl : labels.manifestUrl;
    const accept = download ? 'application/zip, application/json' : 'application/json';
    const response = await fetch(packageUrl(state, path), {
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers: {'X-Skill-Package-Client': '1', 'Accept': accept},
      signal: controller.signal,
    });
    if (!isCurrent(state, controller)) return;
    if (response.ok) return response;
    if (response.status === 401) {
      sessionExpired(state);
    } else if (response.status === 403) {
      clearFiles(state);
      showStatus(state, labels.labelDenied, 'danger', 'retry');
    } else if (response.status === 404) {
      const body = download ? await response.json().catch(() => null) : null;
      if (!isCurrent(state, controller)) return;
      if (body?.error?.code === 'no_package') return showInstructions(state);
      clearFiles(state);
      showStatus(state, labels.labelUnavailable, 'warning', 'retry');
    } else if (response.status === 409) {
      showStatus(state, labels.labelIntegrityFailed, 'danger', 'retry');
    } else {
      throw new Error(`package_status_${response.status}`);
    }
  }

  async function downloadArchive(state, controller) {
    const {manifest, labels, revision} = state;
    const expectedSize = Number(manifest.package.archive_size);
    const expectedDigest = String(manifest.package.archive_digest || '').toLowerCase();
    const failed = () => showStatus(state, labels.labelIntegrityFailed, 'danger', 'retry');
    if (!Number.isInteger(expectedSize) || expectedSize < 1 || !/^[0-9a-f]{64}$/.test(expectedDigest)) return failed();

    const response = await readPackage(state, controller, true);
    if (!response || !isCurrent(state, controller)) return;
    const contentType = (response.headers.get('content-type') || '').toLowerCase();
    const responseRevision = response.headers.get('x-skill-revision');
    if (!contentType.startsWith('application/zip') || (responseRevision !== null && Number(responseRevision) !== revision)) {
      return failed();
    }
    const buffer = await response.arrayBuffer();
    if (!isCurrent(state, controller)) return;
    if (buffer.byteLength !== expectedSize) return failed();
    const actualDigest = await sha256Hex(buffer);
    if (!isCurrent(state, controller)) return;
    if (actualDigest !== expectedDigest) return failed();

    const fallback = manifest.filename || `skill-r${revision}.zip`;
    const filename = parseFilename(response.headers.get('content-disposition'), fallback);
    saveArchive(buffer, filename);
    showStatus(state, labels.labelDownloaded.replace('{filename}', filename), 'success');
  }

  async function loadPackage(state, revision, download = false) {
    if (!state.root.isConnected || state.suspended || !Number.isInteger(revision) || revision < 1) return;
    // A preview and its optional ZIP share a single lifetime, including async digest verification.
    state.controller?.abort();
    const controller = new AbortController();
    state.controller = controller;
    const {labels} = state;
    if (!download || state.manifest?.revision !== revision) clearFiles(state);
    state.revision = revision;
    state.revisionBadgeEl.textContent = `${labels.labelRevision} ${revision}`;
    showStatus(state, download ? labels.labelDownloading : labels.labelLoading);
    state.root.setAttribute('aria-busy', 'true');
    try {
      if (!state.manifest) {
        const response = await readPackage(state, controller, false);
        if (!response || !isCurrent(state, controller)) return;
        const manifest = await response.json();
        if (!isCurrent(state, controller)) return;
        if (
          manifest.scope_id !== labels.scope || manifest.artifact_id !== labels.artifact
          || Number(manifest.revision) !== revision
        ) {
          throw new Error('manifest_identity_mismatch');
        }
        if (!manifest.has_package) return showInstructions(state);
        renderManifest(state, manifest);
      }
      if (download) await downloadArchive(state, controller);
      else showStatus(state);
    } catch {
      if (!isCurrent(state, controller)) return;
      if (!state.manifest) clearFiles(state);
      showStatus(state, labels.labelTransferFailed, 'warning', 'retry');
    } finally {
      if (state.controller === controller) {
        state.controller = null;
        state.root.removeAttribute('aria-busy');
      }
    }
  }

  let panel = null;
  let pendingRestore = null;

  function suspend(state) {
    state.suspended = true;
    state.controller?.abort();
    state.root.removeAttribute('aria-busy');
    clearFiles(state);
    showStatus(state);
    state.reloadEl.disabled = true;
    document.querySelectorAll('[data-history-package-preview]').forEach(button => { button.disabled = true; });
    document.querySelectorAll('[data-history-package-download]').forEach(disableDownload);
  }

  function offerRecovery(state, status) {
    state.navigation = null;
    state.reloadEl.disabled = false;
    if (status === 401 || status === 403) {
      showStatus(state, state.labels.labelDenied, 'danger', 'signIn');
    } else {
      showStatus(state, state.labels.labelNavigationFailed, 'warning', 'reload');
    }
  }

  function sessionExpired(state) {
    suspend(state);
    offerRecovery(state, 401);
  }

  function trackNavigation(state, xhr) {
    suspend(state);
    state.navigation = xhr;
    // loadend also covers abort, timeout, 204 and history restores outside HTMX's normal request queue.
    xhr.addEventListener('loadend', () => {
      // hx-sync aborts the previous request before it starts the replacement in the same turn.
      setTimeout(() => {
        if (!state.root.isConnected || state.navigation !== xhr) return;
        offerRecovery(state, xhr.status);
      }, 0);
    }, {once: true});
  }

  function mount() {
    const root = document.querySelector('[data-skill-package]');
    if (root === (panel?.root ?? null)) return;
    panel?.controller?.abort();
    panel = null;
    if (!root) return;
    const state = {
      root,
      labels: root.dataset,
      revision: Number(root.dataset.revision),
      controller: null,
      manifest: null,
      suspended: false,
      navigation: null,
      revisionBadgeEl: root.querySelector('[data-package-revision-badge]'),
      summaryEl: root.querySelector('[data-package-summary]'),
      filesEl: root.querySelector('[data-package-files]'),
      statusEl: root.querySelector('[data-package-status]'),
      emptyEl: root.querySelector('[data-package-empty]'),
      downloadEl: root.querySelector('[data-package-download]'),
      reloadEl: root.querySelector('[data-package-reload]'),
    };
    panel = state;
    state.downloadEl.addEventListener('click', event => {
      event.preventDefault();
      void loadPackage(state, state.revision, true);
    });
    state.reloadEl.addEventListener('click', () => {
      if (state.suspended) location.assign(location.href);
      else void loadPackage(state, state.revision);
    });
    if (root.dataset.hasPackage === '1') void loadPackage(state, state.revision);
  }

  document.addEventListener('click', event => {
    const download = event.target.closest('[data-history-package-download]');
    const action = download || event.target.closest('[data-history-package-preview]');
    if (!action) return;
    event.preventDefault();
    if (!panel || panel.suspended) return;
    if (action.dataset.scope !== panel.labels.scope || action.dataset.artifact !== panel.labels.artifact) return;
    void loadPackage(panel, Number(action.dataset.revision), Boolean(download));
    if (!download) panel.root.scrollIntoView?.({behavior: 'smooth', block: 'nearest'});
  });

  document.addEventListener('dashboard:sessionExpired', () => {
    if (panel) sessionExpired(panel);
  });

  document.addEventListener('htmx:beforeSwap', event => {
    const {xhr, target} = event.detail;
    if (panel && xhr.status === 401 && target.id === 'evidence-content') sessionExpired(panel);
  });

  document.addEventListener('htmx:beforeSend', event => {
    const {target, xhr} = event.detail;
    if (target.id === 'workspace') pendingRestore?.abort();
    if (panel && target.contains(panel.root)) trackNavigation(panel, xhr);
  });

  document.addEventListener('htmx:historyCacheMiss', event => {
    pendingRestore?.abort();
    if (!panel && location.pathname !== '/dashboard/skill') return;
    const {xhr} = event.detail;
    pendingRestore = xhr;
    xhr.addEventListener('loadend', () => {
      if (pendingRestore === xhr) pendingRestore = null;
    }, {once: true});
    if (panel) {
      panel.navigation?.abort();
      trackNavigation(panel, xhr);
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    if (!panel || !event.detail.elt.contains(panel.root)) return;
    panel.controller?.abort();
    panel = null;
  });

  document.addEventListener('htmx:historyRestore', mount);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
