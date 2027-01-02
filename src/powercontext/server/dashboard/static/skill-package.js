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
  const supersededXhrs = new WeakSet();
  let activeHistoryXhr = null;
  let activeHistoryPath = null;
  let activeNavigationXhr = null;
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
  const SHA256_RE = /^[0-9a-f]{64}$/;
  const CATEGORY_BADGES = {
    instructions: 'bg-blue-lt',
    references: 'bg-azure-lt',
    scripts: 'bg-orange-lt',
    other: 'bg-secondary-lt',
  };

  function sha256Hex(bytes) {
    const bitLen = bytes.length * 8;
    const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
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
      for (let i = 0; i < 16; i++) w[i] = view.getUint32(offset + i * 4, false);
      for (let i = 16; i < 64; i++) {
        const s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
        const s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      let a = h0;
      let b = h1;
      let c = h2;
      let d = h3;
      let e = h4;
      let f = h5;
      let g = h6;
      let h = h7;
      for (let i = 0; i < 64; i++) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        const ch = (e & f) ^ (~e & g);
        const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const temp2 = (S0 + maj) >>> 0;
        h = g;
        g = f;
        f = e;
        e = (d + temp1) >>> 0;
        d = c;
        c = b;
        b = a;
        a = (temp1 + temp2) >>> 0;
      }
      h0 = (h0 + a) >>> 0;
      h1 = (h1 + b) >>> 0;
      h2 = (h2 + c) >>> 0;
      h3 = (h3 + d) >>> 0;
      h4 = (h4 + e) >>> 0;
      h5 = (h5 + f) >>> 0;
      h6 = (h6 + g) >>> 0;
      h7 = (h7 + h) >>> 0;
    }
    return [h0, h1, h2, h3, h4, h5, h6, h7].map(n => n.toString(16).padStart(8, '0')).join('');
  }

  function formatTemplate(template, values) {
    return Object.entries(values).reduce((text, [key, value]) => text.replaceAll(`{${key}}`, String(value)), template);
  }

  function formatBytes(bytes, includeExact = false) {
    const exact = `${bytes.toLocaleString('en-US')} B`;
    if (bytes < 1024) return exact;
    const units = ['KiB', 'MiB'];
    let value = bytes / 1024;
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    const readable = `${value >= 10 ? value.toFixed(1) : value.toFixed(2)} ${units[index]}`;
    return includeExact ? `${readable} (${exact})` : readable;
  }

  function fileCategory(path) {
    if (path === 'SKILL.md') return 'instructions';
    if (path.startsWith('references/')) return 'references';
    if (path.startsWith('scripts/')) return 'scripts';
    return 'other';
  }

  function groupFiles(files) {
    const map = new Map();
    for (const file of files) {
      const slash = file.path.lastIndexOf('/');
      const dir = slash === -1 ? '' : file.path.slice(0, slash + 1);
      const name = slash === -1 ? file.path : file.path.slice(slash + 1);
      if (!map.has(dir)) map.set(dir, []);
      map.get(dir).push({ ...file, name, category: fileCategory(file.path) });
    }
    const dirs = Array.from(map.keys()).sort((a, b) => {
      if (a === b) return 0;
      if (a === '') return -1;
      if (b === '') return 1;
      return a < b ? -1 : 1;
    });
    return dirs.map(dir => {
      const items = map.get(dir).sort((a, b) => {
        if (dir === '' && a.name === 'SKILL.md') return -1;
        if (dir === '' && b.name === 'SKILL.md') return 1;
        return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
      });
      return { dir, items };
    });
  }

  function readLabels(root) {
    const script = root.querySelector('[data-skill-package-labels]');
    return script ? JSON.parse(script.textContent || '{}') : {};
  }

  function currentPageUrl() {
    return location.pathname + location.search;
  }

  function matchesCurrentUrl(root) {
    const url = new URL(location.href);
    if (url.pathname !== '/dashboard/skill') return false;
    if (url.searchParams.has('scope') && url.searchParams.get('scope') !== root.dataset.scope) return false;
    return (
      url.searchParams.get('artifact') === root.dataset.artifact &&
      url.searchParams.get('revision') === root.dataset.revision
    );
  }

  function cancelSupersededXhr(xhr) {
    if (!xhr || supersededXhrs.has(xhr)) return;
    supersededXhrs.add(xhr);
    if (xhr.readyState !== XMLHttpRequest.DONE) {
      xhr.abort();
    }
  }

  function abortRequests(state) {
    state.manifestController?.abort();
    state.manifestController = null;
    state.downloadController?.abort();
    state.downloadController = null;
    state.requestToken += 1;
    state.downloadToken += 1;
  }

  function clearPackageData(root, state, { clearRevisionLabel = false } = {}) {
    state.manifest = null;
    root.querySelector('[data-skill-package-actions]')?.replaceChildren();
    root.querySelector('[data-skill-package-summary]')?.replaceChildren();
    root.querySelector('[data-skill-package-files]')?.replaceChildren();
    if (clearRevisionLabel) {
      const label = root.querySelector('[data-skill-package-revision-label]');
      if (label) label.textContent = '';
    }
  }

  function renderStatus(root, text, { kind = 'muted', code = null, action = null } = {}) {
    const feedback = root.querySelector('[data-skill-package-feedback]');
    if (!feedback) return;
    feedback.replaceChildren();
    if (!text) return;
    if (kind === 'muted') {
      const p = document.createElement('p');
      p.className = 'text-secondary mb-0';
      p.textContent = text;
      feedback.append(p);
      return;
    }
    const alert = document.createElement('div');
    alert.className = `alert alert-${kind} mb-0 d-flex flex-wrap align-items-center justify-content-between gap-2`;
    alert.setAttribute('role', kind === 'success' ? 'status' : 'alert');
    if (code) alert.dataset.skillPackageError = code;
    const message = document.createElement('span');
    message.textContent = text;
    alert.append(message);
    if (action) alert.append(action);
    feedback.append(alert);
  }

  function makeLinkButton(href, text, primary = false) {
    const link = document.createElement('a');
    link.className = primary ? 'btn btn-primary btn-sm' : 'btn btn-sm';
    link.href = href;
    link.setAttribute('hx-boost', 'false');
    link.textContent = text;
    return link;
  }

  function makeRetryButton(text, onClick) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-sm';
    button.dataset.skillPackageRetry = '';
    button.textContent = text;
    button.addEventListener('click', onClick);
    return button;
  }

  function showHttpFailure(root, state, status, { navigation = false, targetUrl = null } = {}) {
    const labels = state.labels;
    const destination = targetUrl || currentPageUrl();
    if (status === 401) {
      clearPackageData(root, state, { clearRevisionLabel: navigation });
      renderStatus(root, labels.error_401, {
        kind: 'warning',
        code: 'unauthorized',
        action: makeLinkButton(destination, labels.login, true),
      });
      return;
    }
    if (status === 403) {
      clearPackageData(root, state, { clearRevisionLabel: navigation });
      const action = navigation
        ? makeLinkButton(destination, labels.reload)
        : makeRetryButton(labels.retry, () => void loadManifest(root, state));
      renderStatus(root, labels.error_403, { kind: 'warning', code: 'forbidden', action });
      return;
    }
    if (status === 404) {
      clearPackageData(root, state, { clearRevisionLabel: navigation });
      const action = navigation
        ? makeLinkButton(destination, labels.reload)
        : makeRetryButton(labels.retry, () => void loadManifest(root, state));
      renderStatus(root, labels.error_404, { kind: 'warning', code: 'not_found', action });
      return;
    }
    if (navigation) clearPackageData(root, state, { clearRevisionLabel: true });
    const action = navigation
      ? makeLinkButton(destination, labels.reload)
      : makeRetryButton(labels.retry, () => void loadManifest(root, state));
    renderStatus(root, labels.error_transfer, { kind: 'warning', code: 'transfer', action });
  }

  function renderManifest(root, state, payload) {
    const labels = state.labels;
    const pkg = payload.package;
    const actions = root.querySelector('[data-skill-package-actions]');
    const summary = root.querySelector('[data-skill-package-summary]');
    const filesContainer = root.querySelector('[data-skill-package-files]');
    if (!actions || !summary || !filesContainer) return;

    actions.replaceChildren();
    const downloadButton = document.createElement('button');
    downloadButton.type = 'button';
    downloadButton.className = 'btn btn-primary btn-sm';
    downloadButton.dataset.skillPackageDownload = '';
    downloadButton.dataset.revision = String(payload.revision);
    downloadButton.textContent = formatTemplate(labels.download, { revision: payload.revision });
    downloadButton.addEventListener('click', () => void downloadPackage(root, state));
    actions.append(downloadButton);

    summary.replaceChildren();
    const metrics = document.createElement('dl');
    metrics.className = 'skill-package-metrics mb-3';
    const items = [
      [labels.revision, `${labels.revision} ${payload.revision}`, 'revision'],
      [labels.files_count, String(pkg.file_count), 'file-count'],
      [labels.archive_size, formatBytes(pkg.archive_size, true), 'archive-size'],
      [labels.unpacked_size, formatBytes(pkg.uncompressed_size, true), 'unpacked-size'],
    ];
    for (const [labelText, valueText, metricKey] of items) {
      const box = document.createElement('div');
      box.dataset.skillPackageMetric = metricKey;
      const dt = document.createElement('dt');
      dt.textContent = labelText;
      const dd = document.createElement('dd');
      dd.textContent = valueText;
      box.append(dt, dd);
      metrics.append(box);
    }
    const digestRow = document.createElement('p');
    digestRow.className = 'small text-secondary mb-3 text-break';
    digestRow.append(`${labels.digest}: `);
    const digestCode = document.createElement('code');
    digestCode.dataset.skillPackageDigest = pkg.archive_digest;
    digestCode.textContent = pkg.archive_digest;
    digestRow.append(digestCode);
    summary.append(metrics, digestRow);

    filesContainer.replaceChildren();
    const groups = groupFiles(payload.files);
    for (const group of groups) {
      const section = document.createElement('div');
      section.className = 'skill-package-group';
      section.dataset.skillPackageGroup = group.dir || '.';

      const header = document.createElement('div');
      header.className = 'skill-package-group-header';
      const dirCode = document.createElement('code');
      dirCode.textContent = group.dir || labels.directory_root;
      const countBadge = document.createElement('span');
      countBadge.className = 'badge bg-secondary-lt';
      countBadge.textContent = String(group.items.length);
      header.append(dirCode, countBadge);

      const tableWrap = document.createElement('div');
      tableWrap.className = 'table-responsive';
      const table = document.createElement('table');
      table.className = 'table table-sm table-vcenter mb-0 skill-package-table';

      const thead = document.createElement('thead');
      const headRow = document.createElement('tr');
      for (const col of [labels.file_column, labels.type_column, labels.size_column, labels.mode_column]) {
        const th = document.createElement('th');
        th.textContent = col;
        headRow.append(th);
      }
      thead.append(headRow);

      const tbody = document.createElement('tbody');
      for (const file of group.items) {
        const tr = document.createElement('tr');
        tr.dataset.filePath = file.path;
        tr.dataset.fileCategory = file.category;
        tr.dataset.fileSize = String(file.size);
        tr.dataset.fileExecutable = file.executable ? 'true' : 'false';

        const tdFile = document.createElement('td');
        const pathCode = document.createElement('code');
        pathCode.textContent = file.name;
        pathCode.title = file.path;
        tdFile.append(pathCode);

        const tdCategory = document.createElement('td');
        const catBadge = document.createElement('span');
        catBadge.className = `badge ${CATEGORY_BADGES[file.category]}`;
        catBadge.textContent = labels[`category_${file.category}`];
        tdCategory.append(catBadge);

        const tdSize = document.createElement('td');
        tdSize.className = 'text-nowrap skill-package-size';
        tdSize.textContent = formatBytes(file.size);
        tdSize.title = `${file.size.toLocaleString('en-US')} B`;

        const tdExec = document.createElement('td');
        if (file.executable) {
          const execBadge = document.createElement('span');
          execBadge.className = 'badge bg-yellow-lt';
          execBadge.textContent = labels.executable_yes;
          tdExec.append(execBadge);
        } else {
          const nonExec = document.createElement('span');
          nonExec.className = 'text-secondary small';
          nonExec.textContent = labels.executable_no;
          tdExec.append(nonExec);
        }

        tr.append(tdFile, tdCategory, tdSize, tdExec);
        tbody.append(tr);
      }
      table.append(thead, tbody);
      tableWrap.append(table);
      section.append(header, tableWrap);
      filesContainer.append(section);
    }

    renderStatus(root, '');
  }

  function validManifestPayload(root, payload) {
    if (!payload || typeof payload !== 'object') return false;
    if (
      payload.scope_id !== root.dataset.scope ||
      payload.artifact_id !== root.dataset.artifact ||
      String(payload.revision) !== root.dataset.revision
    ) {
      return false;
    }
    if (payload.kind === 'instruction_only') return true;
    const pkg = payload.package;
    if (
      payload.kind !== 'package' ||
      typeof payload.filename !== 'string' ||
      !payload.filename ||
      !pkg ||
      typeof pkg !== 'object' ||
      !Number.isInteger(pkg.file_count) ||
      pkg.file_count < 1 ||
      !Number.isInteger(pkg.archive_size) ||
      pkg.archive_size < 1 ||
      !Number.isInteger(pkg.uncompressed_size) ||
      pkg.uncompressed_size < 1 ||
      typeof pkg.archive_digest !== 'string' ||
      !SHA256_RE.test(pkg.archive_digest) ||
      !Array.isArray(payload.files) ||
      payload.files.length === 0
    ) {
      return false;
    }
    return payload.files.every(
      item =>
        item &&
        typeof item.path === 'string' &&
        item.path.length > 0 &&
        Number.isInteger(item.size) &&
        item.size >= 0 &&
        typeof item.executable === 'boolean',
    );
  }

  async function loadManifest(root, state) {
    if (root.dataset.packageKind !== 'standard') return;
    if (!root.isConnected || state.suspended || state.historyFailed || !matchesCurrentUrl(root)) return;
    abortRequests(state);
    const token = state.requestToken;
    const controller = new AbortController();
    state.manifestController = controller;
    clearPackageData(root, state);
    root.setAttribute('aria-busy', 'true');
    renderStatus(root, state.labels.loading);
    try {
      const response = await fetch(root.dataset.manifestUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.requestToken !== token || state.suspended || state.historyFailed) return;
      if (!response.ok) {
        showHttpFailure(root, state, response.status);
        return;
      }
      const payload = await response.json();
      if (!root.isConnected || state.requestToken !== token || state.suspended || state.historyFailed || !matchesCurrentUrl(root)) return;
      if (!validManifestPayload(root, payload)) {
        clearPackageData(root, state);
        showHttpFailure(root, state, 502);
        return;
      }
      if (payload.kind === 'instruction_only') {
        clearPackageData(root, state);
        renderStatus(root, state.labels.instruction_only);
        return;
      }
      state.manifest = payload;
      renderManifest(root, state, payload);
    } catch {
      if (!root.isConnected || state.requestToken !== token || state.suspended || state.historyFailed) return;
      clearPackageData(root, state);
      showHttpFailure(root, state, 0);
    } finally {
      if (state.manifestController === controller) state.manifestController = null;
      if (root.isConnected && state.requestToken === token) root.removeAttribute('aria-busy');
    }
  }

  async function downloadPackage(root, state) {
    if (!root.isConnected || state.suspended || state.historyFailed || !state.manifest || !matchesCurrentUrl(root)) {
      return;
    }
    const manifest = state.manifest;
    state.downloadController?.abort();
    const controller = new AbortController();
    state.downloadController = controller;
    const token = ++state.downloadToken;
    const button = root.querySelector('[data-skill-package-download]');
    if (button) button.disabled = true;
    renderStatus(root, formatTemplate(state.labels.downloading, { revision: manifest.revision }));
    try {
      const response = await fetch(root.dataset.downloadUrl, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!root.isConnected || state.downloadToken !== token || state.suspended || state.historyFailed) return;
      if (!response.ok) {
        let errorCode = '';
        if (response.status === 502 && (response.headers.get('content-type') || '').includes('application/json')) {
          try {
            errorCode = (await response.json())?.error?.code || '';
          } catch {
            errorCode = '';
          }
        }
        if (!root.isConnected || state.downloadToken !== token || state.suspended || state.historyFailed) return;
        if (errorCode === 'package_integrity_failed') {
          renderStatus(root, state.labels.integrity_failed, { kind: 'danger', code: 'integrity' });
        } else if ([401, 403, 404].includes(response.status)) {
          showHttpFailure(root, state, response.status);
        } else {
          renderStatus(root, state.labels.error_transfer, {
            kind: 'warning',
            code: 'transfer',
            action: makeRetryButton(state.labels.retry, () => void downloadPackage(root, state)),
          });
        }
        return;
      }
      const responseRevision = response.headers.get('X-PowerContext-Skill-Revision');
      if (responseRevision && responseRevision !== String(manifest.revision)) {
        renderStatus(root, state.labels.integrity_failed, { kind: 'danger', code: 'integrity' });
        return;
      }
      const bytes = new Uint8Array(await response.arrayBuffer());
      if (
        !root.isConnected ||
        state.downloadToken !== token ||
        state.suspended ||
        state.historyFailed ||
        !matchesCurrentUrl(root)
      ) {
        return;
      }
      if (
        bytes.byteLength === 0 ||
        bytes.byteLength !== manifest.package.archive_size ||
        sha256Hex(bytes) !== manifest.package.archive_digest
      ) {
        renderStatus(root, state.labels.integrity_failed, { kind: 'danger', code: 'integrity' });
        return;
      }
      const blobUrl = URL.createObjectURL(new Blob([bytes], { type: 'application/zip' }));
      const anchor = document.createElement('a');
      anchor.href = blobUrl;
      anchor.download = manifest.filename;
      anchor.rel = 'noopener';
      anchor.style.display = 'none';
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
      renderStatus(root, formatTemplate(state.labels.downloaded, { filename: manifest.filename }), { kind: 'success' });
    } catch {
      if (!root.isConnected || state.downloadToken !== token || state.suspended || state.historyFailed) return;
      renderStatus(root, state.labels.error_transfer, {
        kind: 'warning',
        code: 'transfer',
        action: makeRetryButton(state.labels.retry, () => void downloadPackage(root, state)),
      });
    } finally {
      if (state.downloadController === controller) state.downloadController = null;
      if (button && button.isConnected && !state.suspended && !state.historyFailed) button.disabled = false;
    }
  }

  function suspendAndClear(root, state, xhr = null) {
    state.suspended = true;
    state.historyFailed = false;
    state.navigationXhr = xhr;
    abortRequests(state);
    clearPackageData(root, state, { clearRevisionLabel: true });
    renderStatus(root, state.labels.loading);
  }

  function expireSessionInstances() {
    for (const [root, state] of instances) {
      if (!root.isConnected) continue;
      state.suspended = true;
      state.historyFailed = false;
      state.navigationXhr = null;
      abortRequests(state);
      root.removeAttribute('aria-busy');
      showHttpFailure(root, state, 401);
    }
  }

  function failSuspendedInstances(status, xhr = null, targetUrl = null) {
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended) continue;
      if (!state.navigationXhr || state.navigationXhr !== xhr) continue;
      state.historyFailed = true;
      state.navigationXhr = null;
      abortRequests(state);
      root.removeAttribute('aria-busy');
      showHttpFailure(root, state, status, { navigation: true, targetUrl: targetUrl || currentPageUrl() });
    }
  }

  function mount() {
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        abortRequests(state);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-skill-package]').forEach(root => {
      if (instances.has(root)) return;
      const state = {
        labels: readLabels(root),
        manifestController: null,
        downloadController: null,
        requestToken: 0,
        downloadToken: 0,
        manifest: null,
        suspended: false,
        navigationXhr: null,
        historyFailed: false,
      };
      instances.set(root, state);
      if (root.dataset.packageKind === 'standard' && matchesCurrentUrl(root)) void loadManifest(root, state);
    });
  }

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const xhr = event.detail.xhr || null;
    if (event.detail.target?.id === 'workspace') {
      if (activeHistoryXhr && activeHistoryXhr !== xhr) {
        cancelSupersededXhr(activeHistoryXhr);
        activeHistoryXhr = null;
        activeHistoryPath = null;
      }
      if (activeNavigationXhr && activeNavigationXhr !== xhr) {
        cancelSupersededXhr(activeNavigationXhr);
      }
      activeNavigationXhr = xhr;
      if (xhr) {
        xhr.addEventListener(
          'loadend',
          () => {
            if (activeNavigationXhr === xhr) activeNavigationXhr = null;
          },
          { once: true },
        );
      }
    }
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const scopeChanged = url.searchParams.has('scope') && url.searchParams.get('scope') !== root.dataset.scope;
      const artifactChanged =
        url.pathname === '/dashboard/skill' && url.searchParams.get('artifact') !== root.dataset.artifact;
      const revisionChanged =
        url.pathname === '/dashboard/skill' && url.searchParams.get('revision') !== root.dataset.revision;
      if (url.pathname !== location.pathname || scopeChanged || artifactChanged || revisionChanged) {
        suspendAndClear(root, state, xhr);
      }
    }
  });

  document.addEventListener('htmx:beforeSwap', event => {
    const xhr = event.detail?.xhr || null;
    if (xhr && supersededXhrs.has(xhr)) {
      event.detail.shouldSwap = false;
      return;
    }
    if (event.detail?.target?.id === 'workspace' && activeHistoryXhr && xhr && xhr !== activeHistoryXhr) {
      event.detail.shouldSwap = false;
    }
  });

  for (const name of ['htmx:responseError', 'htmx:sendError', 'htmx:timeout']) {
    document.addEventListener(name, event => {
      const xhr = event.detail?.xhr || null;
      if (xhr && supersededXhrs.has(xhr)) return;
      const targetUrl =
        event.detail?.pathInfo?.finalRequestPath || event.detail?.pathInfo?.requestPath || currentPageUrl();
      failSuspendedInstances(xhr?.status || 0, xhr, targetUrl);
    });
  }

  document.addEventListener('htmx:historyCacheMiss', event => {
    const xhr = event.detail?.xhr || null;
    if (activeHistoryXhr && activeHistoryXhr !== xhr) {
      cancelSupersededXhr(activeHistoryXhr);
    }
    if (activeNavigationXhr && activeNavigationXhr !== xhr) {
      cancelSupersededXhr(activeNavigationXhr);
      activeNavigationXhr = null;
    }
    activeHistoryXhr = xhr;
    activeHistoryPath = currentPageUrl();
    for (const [root, state] of instances) {
      if (!root.isConnected) continue;
      suspendAndClear(root, state, xhr);
    }
    if (xhr) {
      xhr.addEventListener(
        'loadend',
        () => {
          if (activeHistoryXhr === xhr) {
            activeHistoryXhr = null;
            activeHistoryPath = null;
          }
        },
        { once: true },
      );
      const onNetworkFailure = () => {
        if (supersededXhrs.has(xhr)) return;
        failSuspendedInstances(xhr.status || 0, xhr, currentPageUrl());
      };
      xhr.addEventListener('error', onNetworkFailure, { once: true });
      xhr.addEventListener('abort', onNetworkFailure, { once: true });
    }
  });

  window.addEventListener('popstate', () => {
    if (activeHistoryXhr && activeHistoryPath !== currentPageUrl()) {
      cancelSupersededXhr(activeHistoryXhr);
      activeHistoryXhr = null;
      activeHistoryPath = null;
    }
  });

  document.addEventListener('htmx:historyCacheMissLoadError', event => {
    const xhr = event.detail?.xhr || null;
    if (xhr && supersededXhrs.has(xhr)) return;
    failSuspendedInstances(xhr?.status || 0, xhr, currentPageUrl());
  });

  document.addEventListener('htmx:beforeHistorySave', () => {
    for (const [root, state] of instances) {
      state.suspended = true;
      abortRequests(state);
      clearPackageData(root, state);
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      abortRequests(state);
      instances.delete(root);
    }
  });

  document.addEventListener('dashboard:session-expired', event => {
    const xhr = event.detail?.xhr || null;
    if (xhr && supersededXhrs.has(xhr)) return;
    expireSessionInstances();
  });

  document.addEventListener('htmx:historyRestore', mount);
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
