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
((rootScope) => {
  const SHA256_HEX = /^[0-9a-f]{64}$/;
  const BASE64_PATTERN = /^[A-Za-z0-9+/]*={0,2}$/;

  function normalizeSha256Digest(value) {
    if (typeof value !== 'string') return null;
    let text = value.trim();
    if (text.startsWith('sha256:')) text = text.slice(7);
    return SHA256_HEX.test(text) ? text : null;
  }

  function classifyPackageFile(path) {
    if (path === 'SKILL.md') return 'instructions';
    if (typeof path === 'string' && path.startsWith('scripts/')) return 'scripts';
    if (typeof path === 'string' && path.startsWith('references/')) return 'references';
    return 'other';
  }

  function formatBytes(size) {
    const value = Number(size);
    if (!Number.isFinite(value) || value < 0) return '0 B';
    if (value < 1024) return `${value} B`;
    if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB (${value.toLocaleString('en-US')} B)`;
    return `${(value / (1024 * 1024)).toFixed(2)} MB (${value.toLocaleString('en-US')} B)`;
  }

  function buildDownloadFilename(name, artifactId, revision) {
    for (const candidate of [name, artifactId]) {
      if (typeof candidate === 'string' && candidate.trim()) {
        const cleaned = candidate
          .trim()
          .replace(/[^A-Za-z0-9._-]+/g, '-')
          .replace(/-{2,}/g, '-')
          .replace(/^[-.]+|[-.]+$/g, '');
        if (cleaned) return `${cleaned.slice(0, 64)}-r${revision}.zip`;
      }
    }
    return `skill-r${revision}.zip`;
  }

  function groupPackageFiles(files) {
    const buckets = new Map();
    let unpackedSize = 0;
    for (const raw of files || []) {
      const path = String(raw.path || '');
      const lastSlash = path.lastIndexOf('/');
      const directory = lastSlash === -1 ? '' : path.slice(0, lastSlash + 1);
      const name = lastSlash === -1 ? path : path.slice(lastSlash + 1);
      const size = Number(raw.size);
      const safeSize = Number.isInteger(size) && size >= 0 ? size : 0;
      unpackedSize += safeSize;
      const entry = {
        path,
        name,
        size: safeSize,
        sizeLabel: formatBytes(safeSize),
        executable: Boolean(raw.executable),
        mediaType: String(raw.media_type || ''),
        digest: String(raw.digest || ''),
        category: classifyPackageFile(path),
      };
      if (!buckets.has(directory)) buckets.set(directory, []);
      buckets.get(directory).push(entry);
    }

    const directories = Array.from(buckets.keys()).sort((left, right) => {
      if (left === '' && right !== '') return -1;
      if (right === '' && left !== '') return 1;
      return left < right ? -1 : left > right ? 1 : 0;
    });

    const groups = directories.map(directory => {
      const items = buckets.get(directory).sort((left, right) => {
        if (left.path === 'SKILL.md' && right.path !== 'SKILL.md') return -1;
        if (right.path === 'SKILL.md' && left.path !== 'SKILL.md') return 1;
        return left.path < right.path ? -1 : left.path > right.path ? 1 : 0;
      });
      const category =
        directory === '' && items.some(item => item.category === 'instructions')
          ? 'instructions'
          : directory.startsWith('scripts/')
            ? 'scripts'
            : directory.startsWith('references/')
              ? 'references'
              : 'other';
      return {
        directory,
        isRoot: directory === '',
        category,
        fileCount: items.length,
        files: items,
      };
    });

    return {groups, unpackedSize};
  }

  function decodeBase64Strict(encoded) {
    if (typeof encoded !== 'string' || encoded.length === 0 || encoded.length % 4 !== 0 || !BASE64_PATTERN.test(encoded)) {
      throw new Error('invalid_base64');
    }
    if (typeof atob === 'function') {
      const binary = atob(encoded);
      const bytes = new Uint8Array(binary.length);
      for (let index = 0; index < binary.length; index += 1) {
        bytes[index] = binary.charCodeAt(index);
      }
      return bytes;
    }
    if (typeof Buffer !== 'undefined') {
      return new Uint8Array(Buffer.from(encoded, 'base64'));
    }
    throw new Error('base64_decoder_unavailable');
  }

  function getWebCryptoSubtle(subtle) {
    if (subtle && typeof subtle.digest === 'function') return subtle;
    const cryptoApi =
      typeof crypto !== 'undefined' ? crypto : rootScope && rootScope.crypto ? rootScope.crypto : null;
    if (cryptoApi && cryptoApi.subtle && typeof cryptoApi.subtle.digest === 'function') {
      return cryptoApi.subtle;
    }
    return null;
  }

  function hasWebCryptoDigest(subtle) {
    return getWebCryptoSubtle(subtle) !== null;
  }

  async function sha256Hex(bytes, subtle) {
    const cryptoSubtle = getWebCryptoSubtle(subtle);
    if (!cryptoSubtle) {
      throw new Error('web_crypto_unavailable');
    }
    const buffer = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
    const digest = await cryptoSubtle.digest('SHA-256', buffer);
    return Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('');
  }

  async function verifyArchiveIntegrity(bytes, expectedSize, expectedDigest, subtle) {
    if (!(bytes instanceof Uint8Array) || bytes.byteLength === 0) {
      return {ok: false, reason: 'empty_archive'};
    }
    if (!Number.isInteger(expectedSize) || expectedSize <= 0 || bytes.byteLength !== expectedSize) {
      return {ok: false, reason: 'size_mismatch', actualSize: bytes.byteLength, expectedSize};
    }
    const normalizedExpected = normalizeSha256Digest(expectedDigest);
    if (!normalizedExpected) {
      return {ok: false, reason: 'invalid_digest'};
    }
    const actualDigest = await sha256Hex(bytes, subtle);
    if (actualDigest !== normalizedExpected) {
      return {ok: false, reason: 'digest_mismatch', actualDigest, expectedDigest: normalizedExpected};
    }
    return {ok: true, size: bytes.byteLength, digest: actualDigest};
  }

  function classifyHttpError(status, payload) {
    const code = payload && payload.error && typeof payload.error.code === 'string' ? payload.error.code : '';
    if (status === 401) return 'unauthorized';
    if (status === 403) return 'forbidden';
    if (status === 404) return code === 'instruction_only' ? 'instruction_only' : 'not_found';
    if (status === 502 && code === 'archive_integrity_mismatch') return 'integrity';
    return 'transfer';
  }

  function buildEndpointUrl(base, params) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== null && value !== '') {
        query.set(key, String(value));
      }
    }
    return `${base}?${query.toString()}`;
  }

  function isAbortError(error) {
    return Boolean(error && (error.name === 'AbortError' || error.code === 'ABORT_ERR'));
  }

  function createSkillPackageController(options) {
    const {
      scope,
      artifact,
      revision,
      skillName = '',
      lang = 'en',
      manifestEndpoint = '/dashboard/skill-package/manifest',
      downloadEndpoint = '/dashboard/skill-package/download',
      initialManifest = null,
      fetchImpl = (...args) => fetch(...args),
      subtle = null,
      saveFile,
      onStateChange = () => {},
    } = options;

    const state = {
      scope: String(scope || ''),
      artifact: String(artifact || ''),
      revision: Number(revision),
      skillName: String(skillName || ''),
      lang: String(lang || 'en'),
      manifest: initialManifest || null,
      manifestController: null,
      downloadController: null,
      manifestToken: 0,
      downloadToken: 0,
      accessGeneration: 0,
      suspended: false,
    };

    function matchesCurrent(target) {
      return (
        !state.suspended &&
        state.scope === target.scope &&
        state.artifact === target.artifact &&
        state.revision === target.revision
      );
    }

    function isManifestCurrent(target, token, generation, signal) {
      return (
        matchesCurrent(target) &&
        state.manifestToken === token &&
        state.accessGeneration === generation &&
        !(signal && signal.aborted)
      );
    }

    function isDownloadCurrent(token, generation, signal) {
      return (
        !state.suspended &&
        state.downloadToken === token &&
        state.accessGeneration === generation &&
        !(signal && signal.aborted)
      );
    }

    function isAccessDenied(kind) {
      return kind === 'unauthorized' || kind === 'forbidden';
    }

    function manifestCacheMatches(target) {
      return Boolean(
        state.manifest &&
          state.manifest.packaged === true &&
          state.manifest.scope_id === target.scope &&
          state.manifest.artifact_id === target.artifact &&
          Number(state.manifest.revision) === target.revision
      );
    }

    function abortAll() {
      if (state.manifestController) {
        state.manifestController.abort();
        state.manifestController = null;
      }
      if (state.downloadController) {
        state.downloadController.abort();
        state.downloadController = null;
      }
    }

    function invalidateOutstandingReads() {
      state.accessGeneration += 1;
      state.manifestToken += 1;
      state.downloadToken += 1;
      state.manifest = null;
      abortAll();
    }

    function clear(reason = 'cleared') {
      state.suspended = reason === 'scope_change' || reason === 'unmount';
      invalidateOutstandingReads();
      onStateChange({
        type: 'cleared',
        reason,
        scope: state.scope,
        artifact: state.artifact,
        revision: state.revision,
      });
    }

    function resume() {
      state.suspended = false;
    }

    async function fetchManifestFor(target, signal) {
      const url = buildEndpointUrl(manifestEndpoint, {
        scope: target.scope,
        artifact: target.artifact,
        revision: target.revision,
        lang: state.lang,
      });
      const response = await fetchImpl(url, {
        credentials: 'same-origin',
        cache: 'no-store',
        signal,
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (error) {
        if (isAbortError(error) || (signal && signal.aborted)) {
          throw error;
        }
        payload = null;
      }
      if (signal && signal.aborted) {
        const abortError = new Error('aborted');
        abortError.name = 'AbortError';
        throw abortError;
      }
      if (!response.ok) {
        return {ok: false, kind: classifyHttpError(response.status, payload), status: response.status};
      }
      if (
        !payload ||
        payload.scope_id !== target.scope ||
        payload.artifact_id !== target.artifact ||
        Number(payload.revision) !== target.revision
      ) {
        return {ok: false, kind: 'transfer', status: 502};
      }
      if (payload.packaged === false) {
        return {ok: true, packaged: false, payload};
      }
      if (!payload.package || !Array.isArray(payload.files) || payload.files.length === 0) {
        return {ok: false, kind: 'transfer', status: 502};
      }
      return {ok: true, packaged: true, payload};
    }

    async function loadManifest(override = {}) {
      const target = {
        scope: override.scope !== undefined ? String(override.scope) : state.scope,
        artifact: override.artifact !== undefined ? String(override.artifact) : state.artifact,
        revision: override.revision !== undefined ? Number(override.revision) : state.revision,
      };
      if (override.skillName !== undefined) state.skillName = String(override.skillName || '');
      state.suspended = false;
      state.scope = target.scope;
      state.artifact = target.artifact;
      state.revision = target.revision;
      if (state.manifestController) state.manifestController.abort();
      const controller = new AbortController();
      state.manifestController = controller;
      const token = (state.manifestToken += 1);
      const generation = state.accessGeneration;
      state.manifest = null;

      onStateChange({
        type: 'manifest_loading',
        scope: target.scope,
        artifact: target.artifact,
        revision: target.revision,
      });

      try {
        const result = await fetchManifestFor(target, controller.signal);
        if (!isManifestCurrent(target, token, generation, controller.signal)) {
          return {stale: true};
        }
        if (!result.ok) {
          if (isAccessDenied(result.kind)) {
            invalidateOutstandingReads();
          } else {
            state.manifest = null;
          }
          onStateChange({
            type: 'manifest_error',
            kind: result.kind,
            status: result.status,
            scope: target.scope,
            artifact: target.artifact,
            revision: target.revision,
          });
          return {ok: false, kind: result.kind};
        }
        if (!result.packaged) {
          state.manifest = null;
          onStateChange({
            type: 'instruction_only',
            scope: target.scope,
            artifact: target.artifact,
            revision: target.revision,
          });
          return {ok: true, packaged: false};
        }
        state.manifest = result.payload;
        if (result.payload.name) state.skillName = String(result.payload.name);
        const grouped = groupPackageFiles(result.payload.files);
        onStateChange({
          type: 'manifest_ready',
          scope: target.scope,
          artifact: target.artifact,
          revision: target.revision,
          manifest: result.payload,
          groups: grouped.groups,
          unpackedSize: grouped.unpackedSize,
          filename: buildDownloadFilename(result.payload.name || state.skillName, target.artifact, target.revision),
        });
        return {ok: true, packaged: true, manifest: result.payload};
      } catch (error) {
        if (isAbortError(error) || !isManifestCurrent(target, token, generation, controller.signal)) {
          return {stale: true};
        }
        state.manifest = null;
        onStateChange({
          type: 'manifest_error',
          kind: 'transfer',
          scope: target.scope,
          artifact: target.artifact,
          revision: target.revision,
        });
        return {ok: false, kind: 'transfer'};
      } finally {
        if (state.manifestController === controller) {
          state.manifestController = null;
        }
      }
    }

    async function selectRevision(nextRevision, extra = {}) {
      if (state.downloadController) {
        state.downloadController.abort();
        state.downloadController = null;
      }
      state.downloadToken += 1;
      return loadManifest({
        scope: extra.scope !== undefined ? extra.scope : state.scope,
        artifact: extra.artifact !== undefined ? extra.artifact : state.artifact,
        revision: Number(nextRevision),
        skillName: extra.skillName !== undefined ? extra.skillName : state.skillName,
      });
    }

    async function downloadRevision(requestedRevision = state.revision, extra = {}) {
      const target = {
        scope: extra.scope !== undefined ? String(extra.scope) : state.scope,
        artifact: extra.artifact !== undefined ? String(extra.artifact) : state.artifact,
        revision: Number(requestedRevision),
      };
      if (state.suspended) return {stale: true};
      if (state.downloadController) state.downloadController.abort();
      const controller = new AbortController();
      state.downloadController = controller;
      const token = (state.downloadToken += 1);
      const generation = state.accessGeneration;

      onStateChange({
        type: 'download_started',
        scope: target.scope,
        artifact: target.artifact,
        revision: target.revision,
      });

      try {
        let manifest = manifestCacheMatches(target) ? state.manifest : null;
        if (!manifest) {
          const manifestResult = await fetchManifestFor(target, controller.signal);
          if (!isDownloadCurrent(token, generation, controller.signal)) return {stale: true};
          if (!manifestResult.ok) {
            if (isAccessDenied(manifestResult.kind)) {
              invalidateOutstandingReads();
            }
            onStateChange({
              type: 'download_error',
              kind: manifestResult.kind,
              status: manifestResult.status,
              scope: target.scope,
              artifact: target.artifact,
              revision: target.revision,
            });
            return {ok: false, kind: manifestResult.kind};
          }
          if (!manifestResult.packaged) {
            onStateChange({
              type: 'download_error',
              kind: 'instruction_only',
              scope: target.scope,
              artifact: target.artifact,
              revision: target.revision,
            });
            return {ok: false, kind: 'instruction_only'};
          }
          manifest = manifestResult.payload;
        }

        const downloadUrl = buildEndpointUrl(downloadEndpoint, {
          scope: target.scope,
          artifact: target.artifact,
          revision: target.revision,
          format: 'json',
          lang: state.lang,
        });
        const response = await fetchImpl(downloadUrl, {
          credentials: 'same-origin',
          cache: 'no-store',
          signal: controller.signal,
        });
        if (!isDownloadCurrent(token, generation, controller.signal)) return {stale: true};

        const contentType = response.headers && typeof response.headers.get === 'function'
          ? String(response.headers.get('content-type') || '').toLowerCase()
          : 'application/json';

        if (!response.ok) {
          let payload = null;
          try {
            payload = await response.json();
          } catch (error) {
            if (isAbortError(error) || !isDownloadCurrent(token, generation, controller.signal)) {
              return {stale: true};
            }
            payload = null;
          }
          if (!isDownloadCurrent(token, generation, controller.signal)) {
            return {stale: true};
          }
          const kind = classifyHttpError(response.status, payload);
          if (isAccessDenied(kind)) {
            invalidateOutstandingReads();
          }
          onStateChange({
            type: 'download_error',
            kind,
            status: response.status,
            scope: target.scope,
            artifact: target.artifact,
            revision: target.revision,
          });
          return {ok: false, kind};
        }

        let bytes;
        let filename = buildDownloadFilename(manifest.name || state.skillName, target.artifact, target.revision);
        if (contentType.includes('application/zip')) {
          bytes = new Uint8Array(await response.arrayBuffer());
          if (!isDownloadCurrent(token, generation, controller.signal)) return {stale: true};
        } else {
          const payload = await response.json();
          if (!isDownloadCurrent(token, generation, controller.signal)) return {stale: true};
          if (
            !payload ||
            payload.scope_id !== target.scope ||
            payload.artifact_id !== target.artifact ||
            Number(payload.revision) !== target.revision ||
            !payload.package ||
            typeof payload.archive_base64 !== 'string'
          ) {
            onStateChange({
              type: 'download_error',
              kind: 'integrity',
              scope: target.scope,
              artifact: target.artifact,
              revision: target.revision,
            });
            return {ok: false, kind: 'integrity'};
          }
          if (
            payload.package.archive_size !== manifest.package.archive_size ||
            normalizeSha256Digest(payload.package.archive_digest) !==
              normalizeSha256Digest(manifest.package.archive_digest)
          ) {
            onStateChange({
              type: 'download_error',
              kind: 'integrity',
              scope: target.scope,
              artifact: target.artifact,
              revision: target.revision,
            });
            return {ok: false, kind: 'integrity'};
          }
          try {
            bytes = decodeBase64Strict(payload.archive_base64);
          } catch {
            onStateChange({
              type: 'download_error',
              kind: 'integrity',
              scope: target.scope,
              artifact: target.artifact,
              revision: target.revision,
            });
            return {ok: false, kind: 'integrity'};
          }
          if (typeof payload.filename === 'string' && payload.filename) {
            filename = payload.filename;
          }
        }

        const verified = await verifyArchiveIntegrity(
          bytes,
          manifest.package.archive_size,
          manifest.package.archive_digest,
          subtle
        );
        if (!isDownloadCurrent(token, generation, controller.signal)) return {stale: true};
        if (!verified.ok) {
          onStateChange({
            type: 'download_error',
            kind: 'integrity',
            reason: verified.reason,
            scope: target.scope,
            artifact: target.artifact,
            revision: target.revision,
          });
          return {ok: false, kind: 'integrity', reason: verified.reason};
        }

        if (typeof saveFile === 'function') {
          saveFile(bytes, filename);
        }
        onStateChange({
          type: 'download_complete',
          scope: target.scope,
          artifact: target.artifact,
          revision: target.revision,
          filename,
          size: verified.size,
          digest: verified.digest,
        });
        return {ok: true, filename, size: verified.size, digest: verified.digest, bytes};
      } catch (error) {
        if (isAbortError(error) || !isDownloadCurrent(token, generation, controller.signal)) {
          return {stale: true};
        }
        onStateChange({
          type: 'download_error',
          kind: 'transfer',
          scope: target.scope,
          artifact: target.artifact,
          revision: target.revision,
        });
        return {ok: false, kind: 'transfer'};
      } finally {
        if (state.downloadController === controller) {
          state.downloadController = null;
        }
      }
    }

    return {
      getState: () => ({
        scope: state.scope,
        artifact: state.artifact,
        revision: state.revision,
        skillName: state.skillName,
        manifest: state.manifest,
        suspended: state.suspended,
      }),
      loadManifest,
      selectRevision,
      downloadRevision,
      clear,
      resume,
    };
  }

  function triggerBrowserDownload(bytes, filename) {
    const blob = new Blob([bytes], {type: 'application/zip'});
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.rel = 'noopener';
    link.style.display = 'none';
    document.body.appendChild(link);
    try {
      link.click();
    } finally {
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  }

  function readJsonScript(root, selector) {
    const script = root.querySelector(selector);
    if (!script || !script.textContent) return null;
    try {
      return JSON.parse(script.textContent);
    } catch {
      return null;
    }
  }

  function formatTemplate(template, values) {
    return String(template || '').replace(/\{(\w+)\}/g, (_match, key) =>
      values[key] !== undefined ? String(values[key]) : `{${key}}`
    );
  }

  function errorMessageForKind(labels, kind) {
    const map = {
      unauthorized: labels.error_unauthorized,
      forbidden: labels.error_forbidden,
      not_found: labels.error_not_found,
      instruction_only: labels.instruction_only_body,
      integrity: labels.error_integrity,
      transfer: labels.error_transfer,
    };
    return map[kind] || labels.error_transfer || '';
  }

  function categoryBadge(labels, category) {
    const badge = document.createElement('span');
    const styleMap = {
      instructions: ['badge bg-blue-lt', labels.category_instructions],
      references: ['badge bg-teal-lt', labels.category_references],
      scripts: ['badge bg-orange-lt', labels.category_scripts],
      other: ['badge bg-secondary-lt', labels.category_other],
    };
    const [className, text] = styleMap[category] || styleMap.other;
    badge.className = className;
    badge.textContent = text;
    return badge;
  }

  function renderManifestDom(body, labels, event) {
    body.replaceChildren();
    const summary = document.createElement('dl');
    summary.className = 'skill-package-summary';
    const metrics = [
      [labels.revision, `${labels.revision} ${event.revision}`],
      [labels.file_count, String(event.manifest.files.length)],
      [labels.archive_size, formatBytes(event.manifest.package.archive_size)],
      [labels.unpacked_size, formatBytes(event.unpackedSize)],
    ];
    for (const [term, value] of metrics) {
      const cell = document.createElement('div');
      const dt = document.createElement('dt');
      dt.textContent = term;
      const dd = document.createElement('dd');
      dd.textContent = value;
      cell.append(dt, dd);
      summary.append(cell);
    }
    body.append(summary);

    const tree = document.createElement('div');
    tree.setAttribute('data-skill-package-tree', '');
    tree.className = 'skill-package-tree';

    for (const group of event.groups) {
      const section = document.createElement('div');
      section.className = 'skill-package-group';
      section.dataset.packageDir = group.directory;

      const header = document.createElement('div');
      header.className = 'skill-package-group-header';
      if (group.isRoot) {
        const title = document.createElement('strong');
        title.textContent = labels.root_dir;
        header.append(title);
      } else {
        const code = document.createElement('code');
        code.textContent = group.directory;
        header.append(code);
      }
      const count = document.createElement('span');
      count.className = 'text-secondary small';
      count.textContent = String(group.fileCount);
      header.append(count);
      section.append(header);

      const list = document.createElement('ul');
      list.className = 'list-group list-group-flush skill-package-files';
      for (const file of group.files) {
        const row = document.createElement('li');
        row.className = 'list-group-item skill-package-file-row';
        row.dataset.packageFile = file.path;
        row.dataset.packageCategory = file.category;
        row.dataset.packageExecutable = file.executable ? 'true' : 'false';

        const left = document.createElement('div');
        left.className = 'skill-package-file-main';
        const pathCode = document.createElement('code');
        pathCode.className = 'skill-package-path';
        pathCode.textContent = file.path;
        left.append(pathCode, categoryBadge(labels, file.category));

        const right = document.createElement('div');
        right.className = 'skill-package-file-meta';
        const execNode = document.createElement('span');
        execNode.className = file.executable ? 'badge bg-yellow-lt' : 'text-secondary small';
        execNode.textContent = file.executable ? labels.executable : labels.non_executable;
        const sizeNode = document.createElement('span');
        sizeNode.className = 'text-secondary small skill-package-size';
        sizeNode.textContent = file.sizeLabel;
        right.append(execNode, sizeNode);

        row.append(left, right);
        list.append(row);
      }
      section.append(list);
      tree.append(section);
    }
    body.append(tree);
  }

  function renderInstructionOnlyDom(body, labels) {
    body.replaceChildren();
    const box = document.createElement('div');
    box.className = 'skill-package-notice';
    const title = document.createElement('strong');
    title.textContent = labels.instruction_only_title;
    const text = document.createElement('p');
    text.className = 'text-secondary mb-0 mt-1';
    text.textContent = labels.instruction_only_body;
    box.append(title, text);
    body.append(box);
  }

  function mountDom() {
    if (typeof document === 'undefined') return;
    const instances = new Map();

    function bindRoot(root) {
      if (instances.has(root)) return;
      const labels = readJsonScript(root, '[data-skill-package-labels]') || {};
      const initialManifest = readJsonScript(root, '[data-skill-package-initial]');
      const revisionBadge = root.querySelector('[data-skill-package-revision]');
      const downloadLink = root.querySelector('[data-skill-package-download]');
      const retryButton = root.querySelector('[data-skill-package-retry]');
      const feedback = root.querySelector('[data-skill-package-feedback]');
      const body = root.querySelector('[data-skill-package-body]');

      function setFeedback(text, isError) {
        if (!feedback) return;
        feedback.textContent = text || '';
        feedback.hidden = !text;
        feedback.className = isError ? 'alert alert-warning mb-3' : 'small text-secondary mb-3';
        feedback.setAttribute('role', isError ? 'alert' : 'status');
      }

      function syncHeader(scope, artifact, revision, canDownload) {
        root.dataset.scope = scope;
        root.dataset.artifact = artifact;
        root.dataset.revision = String(revision);
        if (revisionBadge) {
          revisionBadge.textContent = `${labels.revision || 'Revision'} ${revision}`;
        }
        if (downloadLink) {
          downloadLink.dataset.scope = scope;
          downloadLink.dataset.artifact = artifact;
          downloadLink.dataset.revision = String(revision);
          downloadLink.setAttribute(
            'href',
            buildEndpointUrl(root.dataset.downloadEndpoint || '/dashboard/skill-package/download', {
              scope,
              artifact,
              revision,
              lang: root.dataset.lang || 'en',
            })
          );
          downloadLink.hidden = !canDownload;
        }
      }

      const controller = createSkillPackageController({
        scope: root.dataset.scope,
        artifact: root.dataset.artifact,
        revision: Number(root.dataset.revision),
        skillName: root.dataset.skillName || '',
        lang: root.dataset.lang || 'en',
        manifestEndpoint: root.dataset.manifestEndpoint || '/dashboard/skill-package/manifest',
        downloadEndpoint: root.dataset.downloadEndpoint || '/dashboard/skill-package/download',
        initialManifest,
        saveFile: triggerBrowserDownload,
        onStateChange: event => {
          if (!root.isConnected) return;
          if (event.type === 'cleared') {
            body?.replaceChildren();
            setFeedback('', false);
            if (downloadLink) downloadLink.hidden = true;
            return;
          }
          if (event.type === 'manifest_loading') {
            root.setAttribute('aria-busy', 'true');
            root.dataset.packageState = 'loading';
            syncHeader(event.scope, event.artifact, event.revision, false);
            body?.replaceChildren();
            setFeedback(formatTemplate(labels.loading, {revision: event.revision}), false);
            if (retryButton) retryButton.hidden = true;
            return;
          }
          if (event.type === 'manifest_ready') {
            root.removeAttribute('aria-busy');
            root.dataset.packageState = 'packaged';
            syncHeader(event.scope, event.artifact, event.revision, true);
            setFeedback('', false);
            if (retryButton) retryButton.hidden = false;
            if (body) renderManifestDom(body, labels, event);
            return;
          }
          if (event.type === 'instruction_only') {
            root.removeAttribute('aria-busy');
            root.dataset.packageState = 'instruction_only';
            syncHeader(event.scope, event.artifact, event.revision, false);
            setFeedback('', false);
            if (retryButton) retryButton.hidden = true;
            if (body) renderInstructionOnlyDom(body, labels);
            return;
          }
          if (event.type === 'manifest_error') {
            root.removeAttribute('aria-busy');
            root.dataset.packageState = 'error';
            syncHeader(event.scope, event.artifact, event.revision, false);
            body?.replaceChildren();
            setFeedback(errorMessageForKind(labels, event.kind), true);
            if (retryButton) retryButton.hidden = false;
            return;
          }
          if (event.type === 'download_started') {
            root.setAttribute('aria-busy', 'true');
            setFeedback(labels.downloading || '', false);
            return;
          }
          if (event.type === 'download_complete') {
            root.removeAttribute('aria-busy');
            setFeedback(formatTemplate(labels.download_ready, {filename: event.filename}), false);
            return;
          }
          if (event.type === 'download_error') {
            root.removeAttribute('aria-busy');
            if (event.kind === 'unauthorized' || event.kind === 'forbidden') {
              root.dataset.packageState = 'error';
              body?.replaceChildren();
              if (downloadLink) downloadLink.hidden = true;
            }
            setFeedback(errorMessageForKind(labels, event.kind), true);
            if (retryButton) retryButton.hidden = false;
          }
        },
      });

      const entry = {controller, navigation: null};
      instances.set(root, entry);

      if (downloadLink) {
        downloadLink.addEventListener('click', event => {
          const current = controller.getState();
          downloadLink.setAttribute(
            'href',
            buildEndpointUrl(root.dataset.downloadEndpoint || '/dashboard/skill-package/download', {
              scope: current.scope,
              artifact: current.artifact,
              revision: current.revision,
              lang: root.dataset.lang || 'en',
            })
          );
          if (!hasWebCryptoDigest()) return;
          event.preventDefault();
          void controller.downloadRevision(current.revision, {
            scope: current.scope,
            artifact: current.artifact,
          });
        });
      }

      if (retryButton) {
        retryButton.addEventListener('click', () => {
          const current = controller.getState();
          void controller.loadManifest({
            scope: current.scope,
            artifact: current.artifact,
            revision: current.revision,
          });
        });
      }

      const container = root.closest('.skill-reading') || document;
      container.querySelectorAll('[data-skill-package-preview]').forEach(button => {
        if (button.dataset.skillPackageBound === '1') return;
        button.dataset.skillPackageBound = '1';
        button.addEventListener('click', () => {
          const targetScope = button.dataset.scope || root.dataset.scope;
          const targetArtifact = button.dataset.artifact || root.dataset.artifact;
          const targetRevision = Number(button.dataset.revision);
          void controller.selectRevision(targetRevision, {
            scope: targetScope,
            artifact: targetArtifact,
          });
          root.scrollIntoView?.({behavior: 'smooth', block: 'nearest'});
        });
      });

      container.querySelectorAll('#revision-history [data-skill-package-download]').forEach(link => {
        if (link.dataset.skillPackageBound === '1') return;
        link.dataset.skillPackageBound = '1';
        link.addEventListener('click', event => {
          const targetScope = link.dataset.scope || root.dataset.scope;
          const targetArtifact = link.dataset.artifact || root.dataset.artifact;
          const targetRevision = Number(link.dataset.revision);
          link.setAttribute(
            'href',
            buildEndpointUrl(root.dataset.downloadEndpoint || '/dashboard/skill-package/download', {
              scope: targetScope,
              artifact: targetArtifact,
              revision: targetRevision,
              lang: root.dataset.lang || 'en',
            })
          );
          if (!hasWebCryptoDigest()) return;
          event.preventDefault();
          void controller.downloadRevision(targetRevision, {
            scope: targetScope,
            artifact: targetArtifact,
          });
        });
      });
    }

    function mount() {
      for (const [root, entry] of instances) {
        if (!root.isConnected) {
          entry.controller.clear('unmount');
          instances.delete(root);
        }
      }
      document.querySelectorAll('[data-skill-package]').forEach(bindRoot);
    }

    document.addEventListener('htmx:beforeRequest', event => {
      const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
      if (!path) return;
      const url = new URL(path, location.href);
      for (const [root, entry] of instances) {
        if (!event.detail.target?.contains(root)) continue;
        const scopeParam = url.searchParams.get('scope');
        const scopeChanged = url.searchParams.has('scope') && scopeParam !== root.dataset.scope;
        const artifactChanged =
          url.searchParams.has('artifact') && url.searchParams.get('artifact') !== root.dataset.artifact;
        const revisionChanged =
          url.searchParams.has('revision') && url.searchParams.get('revision') !== root.dataset.revision;
        if (url.pathname !== location.pathname || scopeChanged || artifactChanged || revisionChanged) {
          entry.navigation = event.detail.xhr;
          entry.controller.clear('scope_change');
        }
      }
    });

    document.addEventListener('htmx:afterRequest', event => {
      const {xhr} = event.detail;
      for (const [root, entry] of instances) {
        if (!root.isConnected || entry.navigation !== xhr) continue;
        entry.navigation = null;
        entry.controller.resume();
        void entry.controller.loadManifest();
      }
    });

    document.addEventListener('htmx:beforeCleanupElement', event => {
      for (const [root, entry] of instances) {
        if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
        entry.controller.clear('unmount');
        instances.delete(root);
      }
    });

    document.addEventListener('htmx:beforeHistorySave', () => {
      for (const [_root, entry] of instances) {
        entry.controller.clear('unmount');
      }
    });

    document.addEventListener('htmx:load', mount);
    document.addEventListener('DOMContentLoaded', mount);
  }

  const exported = {
    normalizeSha256Digest,
    classifyPackageFile,
    formatBytes,
    buildDownloadFilename,
    groupPackageFiles,
    decodeBase64Strict,
    hasWebCryptoDigest,
    sha256Hex,
    verifyArchiveIntegrity,
    classifyHttpError,
    createSkillPackageController,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = exported;
  } else {
    rootScope.PowerContextSkillPackage = exported;
    mountDom();
  }
})(typeof globalThis !== 'undefined' ? globalThis : window);
