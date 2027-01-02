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
  const panels = new WeakMap();

  function mount(root) {
    if (panels.has(root)) return;
    const field = key => root.querySelector(`[data-related-${key}]`);
    const labels = root.dataset;
    const kinds = JSON.parse(labels.kinds);
    const status = field('status');
    const search = field('search');
    let pending;
    let selected;

    function link(note, title) {
      const anchor = document.createElement('a');
      const params = new URLSearchParams({
        scope: labels.scope, artifact: note.id, revision: note.revision, lang: labels.language,
      });
      anchor.href = `/dashboard/notes?${params}#note-reading`;
      anchor.textContent = title;
      anchor.title = note.id;
      anchor.className = 'text-break text-primary-emphasis';
      return anchor;
    }

    function hideComparison() {
      field('sides').replaceChildren();
      field('diff').hidden = true;
      field('identical').hidden = true;
    }

    function clear() {
      pending?.abort();
      pending = selected = null;
      field('count').textContent = '';
      field('results').hidden = field('retry').hidden = field('retry-wrap').hidden = true;
      field('short').hidden = true;
      field('list').replaceChildren();
      status.textContent = '';
      hideComparison();
    }

    function showMatches({matches, shortened}) {
      field('results').hidden = false;
      field('short').hidden = !shortened;
      field('count').textContent = matches.length || '';
      status.textContent = matches.length ? '' : labels.none;
      for (const note of matches) {
        const row = document.createElement('li');
        row.className = 'list-group-item d-flex justify-content-between align-items-center gap-3 py-2 px-3';
        row.dataset.artifact = note.id;
        const preview = link(note, note.preview);
        preview.classList.replace('text-primary-emphasis', 'text-reset');
        const compare = document.createElement('button');
        compare.type = 'button';
        compare.className = 'btn btn-sm flex-shrink-0';
        compare.textContent = labels.compare;
        compare.setAttribute('aria-label', `${labels.compare} · ${note.id}`);
        compare.addEventListener('click', () => load(note, compare));
        row.append(preview, compare);
        field('list').append(row);
      }
    }

    function showComparison({sides, identical}) {
      field('results').hidden = true;
      field('identical').hidden = !identical;
      field('legend').hidden = identical;
      sides.forEach((note, index) => {
        const side = document.createElement('div');
        side.className = 'col-12 col-md-6';
        const card = document.createElement('div');
        card.className = 'card h-100';
        const header = document.createElement('div');
        header.className = 'card-header py-2 px-3 d-flex align-items-center justify-content-between gap-2';
        const kind = document.createElement('span');
        kind.className = 'small text-secondary';
        kind.textContent = kinds[note.kind] || note.kind;
        const revLink = link(note, `${labels.label} ${note.revision}`);
        revLink.className = `badge ${index ? 'bg-secondary-lt' : 'bg-blue-lt'} text-decoration-none`;
        header.append(kind, revLink);
        const body = document.createElement('div');
        body.className = 'card-body py-3 px-3';
        const text = document.createElement('p');
        text.className = 'text-break mb-0';
        text.style.whiteSpace = 'pre-wrap';
        for (const [changed, value] of note.changes) {
          if (!changed) {
            text.append(value);
          } else {
            const marked = document.createElement(index ? 'ins' : 'del');
            marked.className = index ? 'bg-green-lt text-green px-1 rounded text-decoration-none' : 'bg-red-lt text-red px-1 rounded';
            marked.textContent = value;
            text.append(marked);
          }
        }
        body.append(text);
        const footer = document.createElement('div');
        footer.className = 'card-footer py-2 px-3 small text-secondary';
        const id = document.createElement('code');
        id.className = 'text-break';
        id.textContent = note.id;
        footer.append(id);
        card.append(header, body, footer);
        side.append(card);
        field('sides').append(side);
      });
      status.textContent = '';
      field('diff').hidden = false;
      const back = field('close');
      back.setAttribute('aria-description', field(identical ? 'identical' : 'legend').textContent);
      back.focus();
    }

    async function load(note, button) {
      if (note) {
        pending?.abort();
        hideComparison();
        selected = button;
      } else {
        clear();
      }
      const controller = new AbortController();
      pending = controller;
      const active = () => root.isConnected && pending === controller;
      status.textContent = labels.loading;
      const body = new URLSearchParams({
        scope: labels.scope, artifact: labels.artifact, revision: labels.revision,
      });
      if (note) {
        body.set('other', note.id);
        body.set('other_revision', note.revision);
      }
      try {
        const response = await fetch(note ? '/dashboard/notes/compare' : '/dashboard/notes/related', {
          method: 'POST', body, credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        });
        if (!active()) return;
        if ([401, 403, 404, 410].includes(response.status)) {
          clearPanels(document);
          root.open = true;
          status.textContent = [401, 403].includes(response.status) ? labels.denied : labels.missing;
          return;
        }
        if (!response.ok) throw new Error('read_failed');
        const result = await response.json();
        if (!active()) return;
        if (note) showComparison(result);
        else showMatches(result);
      } catch {
        if (!active()) return;
        status.textContent = note ? labels.compareError : labels.error;
        field('retry').hidden = field('retry-wrap').hidden = Boolean(note);
      } finally {
        if (active()) {
          pending = null;
        }
      }
    }

    search.addEventListener('click', () => root.open ? clear() : load());
    field('retry').addEventListener('click', () => load());
    field('close').addEventListener('click', () => {
      hideComparison();
      field('results').hidden = false;
      selected?.focus();
    });
    panels.set(root, () => {
      clear();
      root.open = false;
    });
  }

  const selector = '[data-related-memories]';
  const init = () => {
    document.querySelectorAll(selector).forEach(mount);
    document.querySelectorAll('[data-artifact-processing]').forEach(panel => {
      if (panel.dataset.relatedAccessWatch) return;
      panel.dataset.relatedAccessWatch = '1';
      new MutationObserver(() => {
        const feedback = panel.querySelector('[data-processing-feedback]');
        const result = panel.querySelector('[data-processing-result]');
        if (feedback?.textContent === panel.dataset.denied && result && !result.childElementCount) {
          clearPanels(document);
        }
      }).observe(panel, {childList: true, subtree: true, characterData: true});
    });
  };
  const clearPanels = container => container?.querySelectorAll(selector).forEach(root => panels.get(root)?.());
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:load', init);
  document.addEventListener('htmx:beforeRequest', event => clearPanels(event.detail.target));
  document.addEventListener('htmx:afterRequest', event => {
    const status = event.detail.xhr?.status;
    if (status === 401 || status === 403) clearPanels(document);
  });
  document.addEventListener('powercontext:access-lost', event => {
    const status = event.detail?.status;
    if (status === 401 || status === 403) clearPanels(document);
  });
  document.addEventListener('htmx:beforeHistorySave', () => clearPanels(document));
  document.addEventListener('htmx:historyCacheMiss', () => clearPanels(document));
  document.addEventListener('htmx:historyCacheMissLoadError', () => clearPanels(document));
  window.addEventListener('pagehide', () => clearPanels(document));
})();
