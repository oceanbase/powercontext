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
  const FAILURES = {401: 'signedOut', 403: 'denied', 404: 'missing'};
  const CHUNK = 512 * 1024;
  let panel = null;

  class PackageError extends Error {
    constructor(reason) {
      super(reason);
      this.reason = reason;
    }
  }

  const content = target => target.root.querySelector('[data-package-content]');

  function say(target, message, failed = false) {
    const feedback = target.root.querySelector('[data-package-feedback]');
    feedback.textContent = message;
    feedback.classList.toggle('text-danger', failed);
  }

  // Stop reads and drop the files. Any later response belongs to an earlier selection.
  function clear(target) {
    target.controller?.abort();
    target.controller = null;
    content(target).replaceChildren();
    target.root.removeAttribute('aria-busy');
    say(target, '');
  }

  async function run(target, message, work) {
    target.controller?.abort();
    const controller = new AbortController();
    target.controller = controller;
    const current = () => target.controller === controller && target.root.isConnected;
    target.root.setAttribute('aria-busy', 'true');
    say(target, message);
    try {
      await work(controller.signal, current);
    } catch (error) {
      if (!current()) return;
      const reason = error instanceof PackageError ? error.reason : 'failed';
      if (Object.values(FAILURES).includes(reason)) content(target).replaceChildren();
      say(target, target.root.dataset[reason], true);
    } finally {
      if (current()) {
        target.controller = null;
        target.root.removeAttribute('aria-busy');
      }
    }
  }

  async function read(url, signal) {
    const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store', signal});
    if (!response.ok) throw new PackageError(FAILURES[response.status] || 'failed');
    return response;
  }

  function load(target) {
    clear(target);
    const {dataset} = target.root;
    return run(target, dataset.loading, async (signal, current) => {
      const response = await read(dataset.manifestUrl, signal);
      const template = document.createElement('template');
      template.innerHTML = await response.text();
      if (!current()) return;
      const manifest = template.content.querySelector('[data-package-manifest]');
      if (!manifest || ['scope', 'artifact', 'revision'].some(key => manifest.dataset[key] !== dataset[key])) {
        throw new PackageError('failed');
      }
      content(target).replaceChildren(manifest);
      say(target, '');
    });
  }

  async function download(target, button) {
    const {archiveSize, archiveDigest, filename} = button.closest('[data-package-manifest]').dataset;
    button.disabled = true;
    await run(target, target.root.dataset.downloading, async (signal, current) => {
      const response = await read(target.root.dataset.archiveUrl, signal);
      const archive = new Uint8Array(await response.arrayBuffer());
      if (archive.length !== Number(archiveSize) || await sha256(archive) !== archiveDigest) {
        throw new PackageError('mismatch');
      }
      if (!current()) return;
      save(archive, filename);
      say(target, target.root.dataset.saved);
    });
    button.disabled = false;
  }

  function save(archive, filename) {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([archive], {type: 'application/zip'}));
    link.download = filename;
    link.click();
    // The browser may start reading the object URL after click() returns.
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  }

  async function sha256(bytes) {
    // Browsers expose Web Crypto only over HTTPS or on localhost.
    if (globalThis.crypto?.subtle) return hex(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)));
    return sha256InChunks(bytes);
  }

  function hex(bytes) {
    return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  }

  // FIPS 180-4 SHA-256, yielding between chunks so the page keeps responding.
  async function sha256InChunks(bytes) {
    const {constants, state} = parameters();
    const words = new Uint32Array(64);
    const whole = bytes.length - bytes.length % 64;
    for (let start = 0; start < whole; start += CHUNK) {
      compress(new DataView(bytes.buffer, bytes.byteOffset + start, Math.min(CHUNK, whole - start)), state, constants, words);
      await new Promise(resolve => setTimeout(resolve));
    }
    const rest = bytes.subarray(whole);
    const tail = new Uint8Array(rest.length < 56 ? 64 : 128);
    tail.set(rest);
    tail[rest.length] = 0x80;
    const view = new DataView(tail.buffer);
    view.setBigUint64(tail.length - 8, BigInt(bytes.length) * 8n);
    compress(view, state, constants, words);
    const digest = new DataView(new ArrayBuffer(32));
    state.forEach((word, index) => digest.setUint32(index * 4, word));
    return hex(new Uint8Array(digest.buffer));
  }

  // The constants are the leading fractional bits of the roots of the first primes.
  function parameters() {
    const primes = [];
    for (let value = 2; primes.length < 64; value++) {
      if (primes.every(prime => value % prime)) primes.push(value);
    }
    const fraction = root => (root - Math.floor(root)) * 2 ** 32;
    return {
      constants: Uint32Array.from(primes, prime => fraction(Math.cbrt(prime))),
      state: Uint32Array.from(primes.slice(0, 8), prime => fraction(Math.sqrt(prime))),
    };
  }

  function compress(view, state, constants, words) {
    const rotate = (value, bits) => value >>> bits | value << 32 - bits;
    for (let offset = 0; offset < view.byteLength; offset += 64) {
      for (let index = 0; index < 16; index++) words[index] = view.getUint32(offset + index * 4);
      for (let index = 16; index < 64; index++) {
        const early = words[index - 15];
        const late = words[index - 2];
        words[index] = words[index - 16] + (rotate(early, 7) ^ rotate(early, 18) ^ early >>> 3)
          + words[index - 7] + (rotate(late, 17) ^ rotate(late, 19) ^ late >>> 10);
      }
      let [a, b, c, d, e, f, g, h] = state;
      for (let index = 0; index < 64; index++) {
        const first = h + (rotate(e, 6) ^ rotate(e, 11) ^ rotate(e, 25)) + (e & f ^ ~e & g)
          + constants[index] + words[index] | 0;
        const second = (rotate(a, 2) ^ rotate(a, 13) ^ rotate(a, 22)) + (a & b ^ a & c ^ b & c) | 0;
        h = g; g = f; f = e; e = d + first | 0;
        d = c; c = b; b = a; a = first + second | 0;
      }
      [a, b, c, d, e, f, g, h].forEach((value, index) => { state[index] += value; });
    }
  }

  function mount() {
    const root = document.querySelector('[data-skill-package]');
    if (root === (panel?.root ?? null)) return;
    panel?.controller?.abort();
    panel = root && {root, controller: null, navigation: null};
    if (!panel) return;
    const target = panel;
    root.addEventListener('click', event => {
      const button = event.target.closest('[data-package-download]');
      if (button) void download(target, button);
      else if (event.target.closest('[data-package-reload]')) void load(target);
    });
    void load(target);
  }

  // Leaving this revision, Skill or Scope ends its reads before the next page arrives.
  document.addEventListener('htmx:beforeRequest', event => {
    if (!panel || !event.detail.target?.contains(panel.root)) return;
    panel.navigation = event.detail.xhr;
    clear(panel);
  });
  // A navigation that ends without replacing the page leaves this revision selected.
  document.addEventListener('htmx:afterRequest', event => {
    if (!panel?.root.isConnected || panel.navigation !== event.detail.xhr) return;
    panel.navigation = null;
    void load(panel);
  });
  // Back and Forward fetch the page outside the request events above.
  document.addEventListener('htmx:historyCacheMiss', () => {
    if (panel) clear(panel);
  });
  document.addEventListener('htmx:load', mount);
  document.addEventListener('DOMContentLoaded', mount);
})();
