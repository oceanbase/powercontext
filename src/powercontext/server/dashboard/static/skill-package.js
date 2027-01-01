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

  function buildPackageUrl(basePath, scope, artifact, revision) {
    const url = new URL(basePath, location.href);
    url.searchParams.set('scope', scope);
    url.searchParams.set('artifact', artifact);
    url.searchParams.set('revision', String(revision));
    return url.toString();
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {sha256Hex, sha256HexPure, formatBytes, parseFilename};
  }
  if (typeof document === 'undefined') return;

  const instances = new Map();

  function clearStatus(state) {
    state.statusEl.replaceChildren();
    state.statusEl.className = 'small mt-2';
    state.statusEl.hidden = true;
  }

  function showStatus(state, message, tone, {retry = false, reloadPage = false, signIn = false} = {}) {
    state.statusEl.replaceChildren();
    const classes = ['mt-3'];
    if (tone === 'danger') classes.push('alert', 'alert-danger', 'mb-0');
    else if (tone === 'warning') classes.push('alert', 'alert-warning', 'mb-0');
    else if (tone === 'success') classes.push('alert', 'alert-success', 'mb-0');
    else if (tone === 'info') classes.push('alert', 'alert-info', 'mb-0');
    else classes.push('text-secondary', 'small');
    state.statusEl.className = classes.join(' ');
    const text = document.createElement('span');
    text.textContent = message;
    state.statusEl.append(text);
    if (signIn) {
      const link = document.createElement('a');
      link.className = 'btn btn-sm ms-2';
      link.setAttribute('hx-boost', 'false');
      link.href = location.href;
      link.textContent = state.root.dataset.labelSignIn;
      state.statusEl.append(link);
    } else if (reloadPage) {
      const link = document.createElement('a');
      link.className = 'btn btn-sm ms-2';
      link.setAttribute('hx-boost', 'false');
      link.href = location.href;
      link.textContent = state.root.dataset.labelReloadPage;
      state.statusEl.append(link);
    }
    if (retry && !state.navigationFailed) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn btn-sm ms-2';
      button.setAttribute('data-package-retry', '');
      button.textContent = state.root.dataset.labelReload;
      button.addEventListener('click', () => void loadManifest(state, state.selectedRevision));
      state.statusEl.append(button);
    }
    state.statusEl.hidden = false;
  }

  function setHistoryButtonsDisabled(disabled) {
    document.querySelectorAll('[data-history-package-preview], [data-history-package-download]').forEach(el => {
      if (el.tagName === 'BUTTON') {
        el.disabled = disabled;
      } else if (disabled) {
        el.setAttribute('aria-disabled', 'true');
        el.classList.add('disabled');
      } else {
        el.removeAttribute('aria-disabled');
        el.classList.remove('disabled');
      }
    });
  }

  function setRevisionBadge(state, revision) {
    if (state.revisionBadgeEl) {
      state.revisionBadgeEl.textContent = `${state.root.dataset.labelRevision} ${revision}`;
    }
  }

  function updateDownloadControl(state, revision, visible, filename) {
    if (!state.downloadEl) return;
    if (!visible) {
      state.downloadEl.hidden = true;
      state.downloadEl.setAttribute('aria-disabled', 'true');
      state.downloadEl.classList.add('disabled');
      state.downloadEl.removeAttribute('href');
      return;
    }
    state.downloadEl.hidden = false;
    state.downloadEl.removeAttribute('aria-disabled');
    state.downloadEl.classList.remove('disabled');
    state.downloadEl.dataset.revision = String(revision);
    if (filename) state.downloadEl.dataset.filename = filename;
    state.downloadEl.href = buildPackageUrl(
      state.root.dataset.downloadUrl,
      state.scope,
      state.artifact,
      revision,
    );
  }

  function clearPackageData(state) {
    state.manifest = null;
    state.manifestRevision = null;
    state.filesEl.replaceChildren();
    state.summaryEl.replaceChildren();
    state.summaryEl.hidden = true;
    if (state.emptyEl) state.emptyEl.hidden = true;
    updateDownloadControl(state, state.selectedRevision, false);
  }

  function invalidate(state, {clearDom = true, suspend = false} = {}) {
    state.epoch += 1;
    state.root.removeAttribute('aria-busy');
    for (const controller of state.controllers) {
      controller.abort();
    }
    state.controllers.clear();
    if (suspend) state.suspended = true;
    if (clearDom) clearPackageData(state);
    return state.epoch;
  }

  function isCurrent(state, epoch) {
    return state.root.isConnected && !state.suspended && !state.navigationFailed && state.epoch === epoch;
  }

  function trackController(state) {
    const controller = new AbortController();
    state.controllers.add(controller);
    return controller;
  }

  function releaseController(state, controller) {
    state.controllers.delete(controller);
  }

  function renderSummary(state, manifest) {
    const pkg = manifest.package;
    state.summaryEl.replaceChildren();
    const metrics = [
      [state.root.dataset.labelRevision, String(manifest.revision)],
      [state.root.dataset.labelFileCount, String(pkg.file_count)],
      [state.root.dataset.labelArchiveSize, formatBytes(pkg.archive_size)],
      [state.root.dataset.labelUnpackedSize, formatBytes(pkg.uncompressed_size)],
    ];
    for (const [label, value] of metrics) {
      const item = document.createElement('div');
      item.className = 'skill-package-metric';
      const dt = document.createElement('span');
      dt.className = 'text-secondary small d-block';
      dt.textContent = label;
      const dd = document.createElement('strong');
      dd.textContent = value;
      item.append(dt, dd);
      state.summaryEl.append(item);
    }
    state.summaryEl.hidden = false;
  }

  function categoryInfo(root, category) {
    if (category === 'instructions') return {label: root.dataset.labelCatInstructions, cls: 'bg-blue-lt'};
    if (category === 'reference') return {label: root.dataset.labelCatReference, cls: 'bg-azure-lt'};
    if (category === 'script') return {label: root.dataset.labelCatScript, cls: 'bg-orange-lt'};
    return {label: root.dataset.labelCatOther, cls: 'bg-secondary-lt'};
  }

  function renderManifest(state, manifest) {
    state.manifest = manifest;
    state.manifestRevision = manifest.revision;
    state.selectedRevision = manifest.revision;
    setRevisionBadge(state, manifest.revision);
    if (state.emptyEl) state.emptyEl.hidden = true;
    renderSummary(state, manifest);
    updateDownloadControl(state, manifest.revision, true, manifest.filename);

    state.filesEl.replaceChildren();
    const groups = Array.isArray(manifest.groups) ? manifest.groups : [];
    for (const group of groups) {
      const section = document.createElement('div');
      section.className = 'skill-package-group mb-3';
      section.dataset.packageDir = group.directory;

      const heading = document.createElement('h3');
      heading.className = 'h5 mb-2 text-secondary';
      heading.textContent = group.directory === '.'
        ? state.root.dataset.labelRootDir
        : `${group.directory}/`;
      section.append(heading);

      const tableWrap = document.createElement('div');
      tableWrap.className = 'table-responsive';
      const table = document.createElement('table');
      table.className = 'table table-sm table-vcenter mb-0';
      const thead = document.createElement('thead');
      const headRow = document.createElement('tr');
      for (const title of [
        state.root.dataset.labelColPath,
        state.root.dataset.labelColKind,
        state.root.dataset.labelColExecutable,
        state.root.dataset.labelColSize,
      ]) {
        const th = document.createElement('th');
        th.textContent = title;
        headRow.append(th);
      }
      thead.append(headRow);
      table.append(thead);

      const tbody = document.createElement('tbody');
      for (const file of group.files) {
        const row = document.createElement('tr');
        row.dataset.filePath = file.path;
        row.dataset.fileCategory = file.category;
        row.dataset.fileExecutable = file.executable ? 'true' : 'false';

        const pathCell = document.createElement('td');
        const code = document.createElement('code');
        code.textContent = file.path;
        pathCell.append(code);

        const kindCell = document.createElement('td');
        const cat = categoryInfo(state.root, file.category);
        const catBadge = document.createElement('span');
        catBadge.className = `badge ${cat.cls}`;
        catBadge.textContent = cat.label;
        kindCell.append(catBadge);

        const execCell = document.createElement('td');
        const execBadge = document.createElement('span');
        execBadge.className = file.executable ? 'badge bg-yellow-lt' : 'badge bg-secondary-lt';
        execBadge.textContent = file.executable
          ? state.root.dataset.labelExecutableYes
          : state.root.dataset.labelExecutableNo;
        execCell.append(execBadge);

        const sizeCell = document.createElement('td');
        sizeCell.className = 'text-nowrap';
        sizeCell.dataset.fileSize = String(file.size);
        sizeCell.textContent = formatBytes(file.size);

        row.append(pathCell, kindCell, execCell, sizeCell);
        tbody.append(row);
      }
      table.append(tbody);
      tableWrap.append(table);
      section.append(tableWrap);
      state.filesEl.append(section);
    }
  }

  function renderInstructionOnly(state, revision) {
    clearPackageData(state);
    state.selectedRevision = revision;
    setRevisionBadge(state, revision);
    clearStatus(state);
    if (state.emptyEl) {
      state.emptyEl.textContent = state.root.dataset.labelInstructionOnly;
      state.emptyEl.hidden = false;
    } else {
      showStatus(state, state.root.dataset.labelInstructionOnly, 'info');
    }
  }

  function handleAccessLoss(state, status) {
    // Invalidate all outstanding reads so an earlier slow response can never restore stale files.
    invalidate(state, {clearDom: true, suspend: false});
    showStatus(state, state.root.dataset.labelDenied, 'danger', {
      retry: status !== 401,
      signIn: status === 401,
    });
  }

  async function fetchManifestData(state, revision, epoch) {
    const controller = trackController(state);
    try {
      const url = buildPackageUrl(
        state.root.dataset.manifestUrl,
        state.scope,
        state.artifact,
        revision,
      );
      const response = await fetch(url, {
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: {'X-Skill-Package-Client': '1', 'Accept': 'application/json'},
        signal: controller.signal,
      });
      if (!isCurrent(state, epoch)) return {cancelled: true};
      if (response.status === 401 || response.status === 403) {
        handleAccessLoss(state, response.status);
        return {handled: true};
      }
      if (response.status === 404) {
        invalidate(state, {clearDom: true});
        showStatus(state, state.root.dataset.labelUnavailable, 'warning', {retry: true});
        return {handled: true};
      }
      if (response.status === 409) {
        invalidate(state, {clearDom: true});
        showStatus(state, state.root.dataset.labelIntegrityFailed, 'danger', {retry: true});
        return {handled: true};
      }
      if (!response.ok) {
        throw new Error(`manifest_status_${response.status}`);
      }
      const data = await response.json();
      if (!isCurrent(state, epoch)) return {cancelled: true};
      if (
        !data
        || data.scope_id !== state.scope
        || data.artifact_id !== state.artifact
        || Number(data.revision) !== Number(revision)
      ) {
        throw new Error('manifest_identity_mismatch');
      }
      return {data};
    } finally {
      releaseController(state, controller);
    }
  }

  async function loadManifest(state, revision) {
    if (!state.root.isConnected || state.suspended || state.navigationFailed) return;
    const targetRevision = Number(revision);
    if (!Number.isInteger(targetRevision) || targetRevision < 1) return;
    const epoch = invalidate(state, {clearDom: true, suspend: false});
    state.selectedRevision = targetRevision;
    setRevisionBadge(state, targetRevision);
    showStatus(state, state.root.dataset.labelLoading, 'muted');
    state.root.setAttribute('aria-busy', 'true');
    try {
      const result = await fetchManifestData(state, targetRevision, epoch);
      if (result.cancelled || result.handled || !isCurrent(state, epoch)) return;
      const manifest = result.data;
      if (!manifest.has_package) {
        renderInstructionOnly(state, targetRevision);
        return;
      }
      renderManifest(state, manifest);
      clearStatus(state);
    } catch {
      if (!isCurrent(state, epoch)) return;
      clearPackageData(state);
      showStatus(state, state.root.dataset.labelTransferFailed, 'warning', {retry: true});
    } finally {
      if (state.root.isConnected && state.epoch === epoch) {
        state.root.removeAttribute('aria-busy');
      }
    }
  }

  async function downloadRevision(state, revision) {
    if (!state.root.isConnected || state.suspended || state.navigationFailed) return;
    const targetRevision = Number(revision);
    if (!Number.isInteger(targetRevision) || targetRevision < 1) return;

    const reuseManifest = (
      state.manifest
      && state.manifest.has_package
      && Number(state.manifestRevision) === targetRevision
      && state.manifest.scope_id === state.scope
      && state.manifest.artifact_id === state.artifact
    ) ? state.manifest : null;

    // Cancel any outstanding preview or prior download so a slow response cannot race access loss.
    const epoch = invalidate(state, {clearDom: !reuseManifest, suspend: false});
    if (reuseManifest) {
      state.manifest = reuseManifest;
      state.manifestRevision = targetRevision;
    }
    state.selectedRevision = targetRevision;
    setRevisionBadge(state, targetRevision);
    showStatus(state, state.root.dataset.labelDownloading, 'muted');
    state.root.setAttribute('aria-busy', 'true');

    let controller = null;
    try {
      let manifest = reuseManifest;
      if (!manifest) {
        const result = await fetchManifestData(state, targetRevision, epoch);
        if (result.cancelled || result.handled || !isCurrent(state, epoch)) return;
        manifest = result.data;
        if (!manifest.has_package) {
          renderInstructionOnly(state, targetRevision);
          return;
        }
        renderManifest(state, manifest);
      }

      const expectedSize = Number(manifest.package.archive_size);
      const expectedDigest = String(manifest.package.archive_digest || '').toLowerCase();
      if (!Number.isInteger(expectedSize) || expectedSize < 1 || !/^[0-9a-f]{64}$/.test(expectedDigest)) {
        showStatus(state, state.root.dataset.labelIntegrityFailed, 'danger', {retry: true});
        return;
      }

      controller = trackController(state);
      const downloadUrl = buildPackageUrl(
        state.root.dataset.downloadUrl,
        state.scope,
        state.artifact,
        targetRevision,
      );
      const response = await fetch(downloadUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: {'X-Skill-Package-Client': '1', 'Accept': 'application/zip, application/json'},
        signal: controller.signal,
      });
      if (!isCurrent(state, epoch)) return;
      if (response.status === 401 || response.status === 403) {
        handleAccessLoss(state, response.status);
        return;
      }
      if (response.status === 404) {
        let code = '';
        try {
          const body = await response.json();
          code = body?.error?.code || '';
        } catch {
          code = '';
        }
        if (!isCurrent(state, epoch)) return;
        if (code === 'no_package') {
          renderInstructionOnly(state, targetRevision);
        } else {
          invalidate(state, {clearDom: true});
          showStatus(state, state.root.dataset.labelUnavailable, 'warning', {retry: true});
        }
        return;
      }
      if (response.status === 409) {
        showStatus(state, state.root.dataset.labelIntegrityFailed, 'danger', {retry: true});
        return;
      }
      if (!response.ok) {
        throw new Error(`download_status_${response.status}`);
      }

      const contentType = (response.headers.get('content-type') || '').toLowerCase();
      const responseRevision = response.headers.get('x-skill-revision');
      const buffer = await response.arrayBuffer();
      if (!isCurrent(state, epoch)) return;

      if (
        !contentType.startsWith('application/zip')
        || (responseRevision !== null && Number(responseRevision) !== targetRevision)
        || buffer.byteLength === 0
        || buffer.byteLength !== expectedSize
      ) {
        showStatus(state, state.root.dataset.labelIntegrityFailed, 'danger', {retry: true});
        return;
      }

      const actualDigest = await sha256Hex(buffer);
      if (!isCurrent(state, epoch)) return;
      if (actualDigest !== expectedDigest) {
        showStatus(state, state.root.dataset.labelIntegrityFailed, 'danger', {retry: true});
        return;
      }

      const fallbackName = manifest.filename || `skill-r${targetRevision}.zip`;
      const filename = parseFilename(response.headers.get('content-disposition'), fallbackName);
      const blob = new Blob([buffer], {type: 'application/zip'});
      const objectUrl = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = objectUrl;
      link.download = filename;
      link.rel = 'noopener';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
      showStatus(state, state.root.dataset.labelDownloaded.replace('{filename}', filename), 'success');
    } catch {
      if (!isCurrent(state, epoch)) return;
      showStatus(state, state.root.dataset.labelTransferFailed, 'warning', {retry: true});
    } finally {
      if (controller) releaseController(state, controller);
      if (state.root.isConnected && state.epoch === epoch) {
        state.root.removeAttribute('aria-busy');
      }
    }
  }

  function suspendForNavigation(state, xhr, {history = false} = {}) {
    invalidate(state, {clearDom: true, suspend: true});
    state.navigationXhr = xhr || null;
    state.historyNavigation = history;
    setHistoryButtonsDisabled(true);
    clearStatus(state);
  }

  function handleNavigationFailure(state, status) {
    state.navigationFailed = true;
    invalidate(state, {clearDom: true, suspend: true});
    setHistoryButtonsDisabled(true);
    const isAuth = status === 401 || status === 403;
    showStatus(
      state,
      isAuth ? state.root.dataset.labelDenied : state.root.dataset.labelNavigationFailed,
      isAuth ? 'danger' : 'warning',
      {retry: false, reloadPage: !isAuth, signIn: isAuth},
    );
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        invalidate(state, {clearDom: false, suspend: true});
        instances.delete(root);
      }
    }
    const root = document.querySelector('[data-skill-package]');
    if (!root || instances.has(root)) return;

    const state = {
      root,
      scope: root.dataset.scope || '',
      artifact: root.dataset.artifact || '',
      pageRevision: Number(root.dataset.revision || '0'),
      selectedRevision: Number(root.dataset.revision || '0'),
      pageUrl: location.href,
      epoch: 0,
      controllers: new Set(),
      manifest: null,
      manifestRevision: null,
      suspended: false,
      navigationFailed: false,
      navigationXhr: null,
      historyNavigation: false,
      revisionBadgeEl: root.querySelector('[data-package-revision-badge]'),
      summaryEl: root.querySelector('[data-package-summary]'),
      filesEl: root.querySelector('[data-package-files]'),
      statusEl: root.querySelector('[data-package-status]'),
      emptyEl: root.querySelector('[data-package-empty]'),
      downloadEl: root.querySelector('[data-package-download]'),
      reloadEl: root.querySelector('[data-package-reload]'),
    };
    instances.set(root, state);

    if (state.downloadEl) {
      state.downloadEl.addEventListener('click', event => {
        if (state.suspended || state.navigationFailed) {
          event.preventDefault();
          return;
        }
        event.preventDefault();
        const rev = Number(state.downloadEl.dataset.revision || state.selectedRevision);
        void downloadRevision(state, rev);
      });
    }
    if (state.reloadEl) {
      state.reloadEl.addEventListener('click', () => {
        if (state.navigationFailed) {
          location.assign(location.href);
          return;
        }
        if (state.suspended) return;
        void loadManifest(state, state.selectedRevision);
      });
    }

    if (root.dataset.hasPackage === '1') {
      void loadManifest(state, state.pageRevision);
    }
  }

  function activeState() {
    for (const [root, state] of instances) {
      if (root.isConnected) return state;
    }
    return null;
  }

  document.addEventListener('click', event => {
    const target = event.target;
    const previewButton = target?.closest?.('[data-history-package-preview]');
    if (previewButton) {
      const state = activeState();
      if (!state || state.suspended || state.navigationFailed) return;
      if (previewButton.dataset.scope !== state.scope || previewButton.dataset.artifact !== state.artifact) return;
      void loadManifest(state, Number(previewButton.dataset.revision));
      state.root.scrollIntoView?.({behavior: 'smooth', block: 'nearest'});
      return;
    }
    const downloadLink = target?.closest?.('[data-history-package-download]');
    if (downloadLink) {
      event.preventDefault();
      const state = activeState();
      if (!state || state.suspended || state.navigationFailed) return;
      if (downloadLink.dataset.scope !== state.scope || downloadLink.dataset.artifact !== state.artifact) return;
      void downloadRevision(state, Number(downloadLink.dataset.revision));
    }
  });

  document.addEventListener('change', event => {
    if (event.target?.id !== 'scope') return;
    for (const state of instances.values()) {
      suspendForNavigation(state, null, {history: false});
    }
  });

  document.addEventListener('submit', event => {
    if (!event.target?.classList?.contains('scope-form')) return;
    for (const state of instances.values()) {
      suspendForNavigation(state, null, {history: false});
    }
  });

  window.addEventListener('popstate', () => {
    for (const state of instances.values()) {
      suspendForNavigation(state, null, {history: true});
    }
  });

  // HTMX restores history outside the workspace's hx-sync queue. A late restore
  // can replace the whole page, including a newer revision's download control.
  let pendingRestore = null;

  function cancelRestore() {
    pendingRestore?.abort();
    pendingRestore = null;
  }

  document.addEventListener('htmx:historyCacheMiss', event => {
    cancelRestore();
    if (!activeState() && location.pathname !== '/dashboard/skill') return;
    const xhr = event.detail?.xhr;
    for (const state of instances.values()) {
      suspendForNavigation(state, xhr, {history: true});
    }
    if (xhr && typeof xhr.addEventListener === 'function') {
      pendingRestore = xhr;
      xhr.addEventListener('loadend', () => {
        if (pendingRestore === xhr) pendingRestore = null;
      }, {once: true});
      xhr.addEventListener('error', () => {
        if (pendingRestore !== xhr) return;
        for (const state of instances.values()) {
          if (!state.root.isConnected) continue;
          handleNavigationFailure(state, 0);
        }
      }, {once: true});
    }
  });

  for (const eventName of ['htmx:historyCacheMissLoadError', 'htmx:historyCacheMissError']) {
    document.addEventListener(eventName, event => {
      const status = event.detail?.xhr?.status || 0;
      for (const state of instances.values()) {
        if (!state.root.isConnected) continue;
        handleNavigationFailure(state, status);
      }
    });
  }

  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail?.target?.id === 'workspace') cancelRestore();
    const path = event.detail?.pathInfo?.finalRequestPath || event.detail?.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const nextScope = url.searchParams.get('scope');
      const nextArtifact = url.searchParams.get('artifact');
      const nextRevision = url.searchParams.get('revision');
      const leavesRevision = (
        url.pathname !== location.pathname
        || (url.searchParams.has('scope') && nextScope !== state.scope)
        || (url.searchParams.has('artifact') && nextArtifact !== state.artifact)
        || (url.searchParams.has('revision') && Number(nextRevision) !== state.pageRevision)
      );
      if (leavesRevision) {
        suspendForNavigation(state, event.detail.xhr, {history: false});
      }
    }
  });

  for (const eventName of ['htmx:responseError', 'htmx:sendError']) {
    document.addEventListener(eventName, event => {
      const xhr = event.detail?.xhr;
      const status = xhr?.status || 0;
      for (const [root, state] of instances) {
        if (!root.isConnected || !state.suspended) continue;
        if (
          state.historyNavigation
          || state.navigationXhr === xhr
          || location.href !== state.pageUrl
          || event.detail?.target?.contains?.(root)
        ) {
          handleNavigationFailure(state, status);
        }
      }
    });
  }

  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const state of instances.values()) {
      suspendForNavigation(state, null, {history: true});
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      invalidate(state, {clearDom: true, suspend: true});
      instances.delete(root);
    }
  });

  document.addEventListener('htmx:historyRestore', mount);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
