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

  function button(label, className) {
    const node = document.createElement('button');
    node.type = 'button';
    node.className = className;
    node.textContent = label;
    return node;
  }

  // The browser remembers IDs, not a second catalog of possibly stale names.
  function shortcuts(key, report) {
    let saved;
    try { saved = JSON.parse(localStorage.getItem(key)); } catch { /* Storage may be disabled. */ }
    const ids = field => Array.isArray(saved?.[field])
      ? [...new Set(saved[field].filter(id => typeof id === 'string' && id && id.length <= 256))]
      : [];
    const state = {pins: ids('pins').slice(0, 40), recent: ids('recent').slice(0, 6)};
    return {
      state,
      save(interactive) {
        try { localStorage.setItem(key, JSON.stringify(state)); }
        catch { if (interactive) report(); }
      },
    };
  }

  function mount(component, key, t) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => mount(component, key, t), {once: true});
      return;
    }
    if (!component.isConnected) return;
    const select = component.querySelector('select');
    if (select.tomselect) return;
    const root = component.closest('#workspace');
    const form = component.closest('form');
    const current = select.value;
    const controller = new AbortController();
    const {signal} = controller;
    const error = component.querySelector('[data-scope-switch-error]');
    const failure = form.querySelector('[data-scope-error]');
    const directory = root.querySelector('[data-scope-directory]');
    const pins = root.querySelector('[data-scope-pins]');
    const fold = root.querySelector('[data-fold-pins]');
    const more = root.querySelector('[data-all-pins]');
    const catalog = new Map();
    const storage = shortcuts('powercontext.scopes.v1.' + key, () => report(t.scope_pin_error));
    const {state} = storage;
    let navigation;

    function report(message) {
      error.textContent = message;
      error.hidden = false;
    }

    async function options(params) {
      const response = await fetch('/dashboard/scope-options?' + params, {signal, credentials: 'same-origin'});
      if (!response.ok) throw new Error('Scope discovery failed');
      const result = await response.json();
      if (result.storage_key !== key) throw new Error('Dashboard identity changed');
      return result;
    }

    function group(item) {
      if (state.pins.includes(item.scope_id)) return 'pins';
      if (state.recent.includes(item.scope_id) && item.scope_id !== current) return 'recent';
      return item.kind ?? 'other';
    }

    function remember(item) {
      item.$optgroup = group(item);
      catalog.set(item.scope_id, item);
      return item;
    }

    const groups = {
      personal: t.scope_personal, team: t.scope_team, pins: t.scope_pinned, recent: t.scope_recent,
      project: t.scope_project, independent: t.scope_independent, other: t.other_scopes,
    };
    const picker = new TomSelect(select, {
      plugins: ['dropdown_input', 'virtual_scroll'],
      valueField: 'scope_id', labelField: 'display_title', searchField: ['title', 'display_title'],
      preload: true, loadThrottle: 250, maxOptions: null, allowEmptyOption: true,
      optgroups: Object.entries(groups).map(([value, label]) => ({value, label})),
      optgroupField: '$optgroup', lockOptgroupOrder: true,
      controlInput: '<input type="text" maxlength="256">',
      score(query) {
        // Match the server's path separators even when the input has no spaces.
        const words = query.replaceAll('/', ' ').trim().split(/\s+/);
        const score = this.getScoreFunction(words.join(' '));
        const leaf = words.at(-1).toLowerCase();
        return item => (item.title || item.display_title || '').toLowerCase().includes(leaf) ? score(item) : 0;
      },
      firstUrl(query) { return new URLSearchParams({query, current}).toString(); },
      async load(query, callback) {
        const params = this.getUrl(query);
        if (!params) { callback(); return; }
        let result;
        try { result = await options(params); }
        catch {
          if (!signal.aborted) failure.hidden = false;
          callback();
          return;
        }
        if (signal.aborted) return;
        failure.hidden = true;
        this.setNextUrl(query, result.next_cursor
          ? new URLSearchParams({query, current, cursor: result.next_cursor}).toString() : false);
        for (const primary of result.primary || []) this.addOption(remember(primary));
        if (result.parent) this.addOption(remember(result.parent));
        if (result.current) {
          const item = remember(result.current);
          if (this.options[current]) this.updateOption(current, item);
          else this.addOption(item);
          // An empty value may be a pending explicit switch to the entry page.
          if (!navigation && !this.getValue()) this.setValue(current, true);
          if (!state.pins.includes(current) && state.recent[0] !== current) {
            state.recent = [current, ...state.recent.filter(id => id !== current)].slice(0, 6);
            storage.save(false);
          }
        }
        callback(result.items.map(remember));
        paint();
      },
      render: {
        loading_more: () => null, no_more_results: () => null,
        no_results: (_, escape) => `<div class="no-results">${escape(t.scope_no_match)}</div>`,
        item(data, escape) {
          const path = data.path || [data.display_title];
          const name = path.length > 3 ? '… / ' + path.slice(-2).join(' / ') : path.join(' / ');
          const kind = data.kind ? `<small>${escape(groups[data.kind])}&nbsp; / &nbsp;</small>` : '';
          return `<div title="${escape(path.join(' / '))}">${kind}${escape(name)}${data.read_only ? ' · '+escape(t.scope_read_only) : ''}</div>`;
        },
        option(data, escape) {
          const path = data.path?.slice(0, -1).join(' / ');
          const context = path || (['pins', 'recent'].includes(data.$optgroup) && groups[data.kind]);
          const label = context ? `<small>${escape(context)}</small>` : '';
          const read = data.read_only ? `<small>${escape(t.scope_read_only)}</small>` : '';
          return `<div><span>${escape(data.title || data.display_title)}${label}</span>${read}</div>`;
        },
      },
    });
    picker.control_input.placeholder = t.scope_find;
    picker.control.title = t.scope_shortcut;
    picker.control_input.setAttribute('aria-label', t.scope_find);
    picker.control.setAttribute('aria-label', t.scope_label);
    picker.control.setAttribute('aria-keyshortcuts', 'Control+k Meta+k');
    const footer = button(t.scopes + ' →', 'scope-footer');
    footer.addEventListener('mousedown', event => event.preventDefault());
    footer.onclick = () => { picker.close(); directory.click(); };
    picker.dropdown.append(footer);
    document.addEventListener('keydown', event => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' &&
          !document.querySelector('dialog[open], .modal.show') && root.isConnected) {
        event.preventDefault();
        if (picker.isOpen) picker.blur();
        else { picker.focus(); picker.open(); }
      }
    }, {signal});

    function selectItem(item) {
      if (item.scope_id === current) return;
      picker.addOption(item);
      picker.setValue(item.scope_id);
    }

    const dialog = document.createElement('dialog');
    dialog.className = 'scope-pins-dialog';
    dialog.setAttribute('aria-label', t.scope_all_pins);
    const close = button(t.scope_close, 'btn btn-sm');
    close.onclick = () => dialog.close();
    const list = document.createElement('div');
    dialog.append(list, close);
    root.append(dialog);
    more.onclick = () => dialog.showModal();
    fold.onclick = () => {
      pins.hidden = !pins.hidden;
      paint();
    };

    function shortcut(item) {
      const row = document.createElement('div');
      row.className = 'scope-shortcut';
      const target = button(item.title, 'scope-target');
      target.title = item.display_title;
      target.dataset.kind = item.kind || 'independent';
      target.setAttribute('aria-pressed', String(item.scope_id === current));
      target.onclick = () => { dialog.close(); selectItem(item); };
      const path = item.path?.slice(0, -1);
      if (path?.length || item.read_only || groups[item.kind]) {
        const detail = document.createElement('small');
        detail.textContent = [path?.length ? path.slice(-2).join(' / ') : groups[item.kind], item.read_only && t.scope_read_only].filter(Boolean).join(' · ');
        target.append(detail);
      }
      const remove = button('', 'scope-star');
      remove.dataset.pin = item.scope_id;
      row.append(target, remove);
      return row;
    }

    function paint() {
      const items = state.pins.map(id => catalog.get(id)).filter(Boolean);
      fold.hidden = !items.length;
      fold.setAttribute('aria-expanded', String(!pins.hidden));
      fold.querySelector('span').textContent = items.length;
      more.hidden = pins.hidden || items.length <= 3;
      pins.replaceChildren(...items.slice(0, 3).map(shortcut));
      list.replaceChildren(...items.map(shortcut));
      if (!items.length) dialog.close();
      for (const star of root.querySelectorAll('[data-pin]')) {
        const id = star.dataset.pin;
        const pinned = state.pins.includes(id);
        star.hidden = !catalog.has(id) && !star.closest('[data-scope-id]');
        star.setAttribute('aria-pressed', String(pinned));
        star.title = pinned ? t.scope_unpin : t.scope_pin;
        star.setAttribute('aria-label', star.title + ' ' + (catalog.get(id)?.title || star.closest('[data-scope-id]')?.querySelector('strong').textContent || ''));
      }
    }

    root.addEventListener('click', event => {
      const star = event.target.closest('[data-pin]');
      if (!star) return;
      const id = star.dataset.pin;
      if (state.pins.includes(id)) state.pins = state.pins.filter(value => value !== id);
      else if (state.pins.length >= 40) { report(t.scope_pin_limit); return; }
      else {
        if (!catalog.has(id)) {
          const row = star.closest('[data-scope-id]');
          remember(JSON.parse(row.dataset.scopeOption));
        }
        state.pins.unshift(id);
        pins.hidden = false;
      }
      storage.save(true);
      const item = catalog.get(id);
      if (item) {
        remember(item);
        if (picker.options[id]) picker.updateOption(id, item);
        else picker.addOption(item);
      }
      paint();
    }, {signal});

    async function restore() {
      const ids = [...new Set([...state.pins, ...state.recent])];
      if (ids.length) {
        const params = new URLSearchParams();
        for (const id of ids) params.append('shortcut', id);
        const result = await options(params);
        if (signal.aborted) return;
        for (const item of result.items) picker.addOption(remember(item));
        const allowed = new Set(result.items.map(item => item.scope_id));
        // Preserve changes made while the lookup was in flight.
        for (const field of ['pins', 'recent']) {
          state[field] = state[field].filter(id => !ids.includes(id) || allowed.has(id));
        }
        storage.save(false);
        paint();
      }
    }
    paint();
    restore().catch(() => { if (!signal.aborted) failure.hidden = false; });

    // Non-JavaScript clients follow the same authorized, paginated links.
    root.addEventListener('click', async event => {
      const link = event.target.closest('a.scope-branch, a[data-project-more], a[data-scope-next]');
      if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
      event.preventDefault();
      event.stopPropagation();
      if (link.hasAttribute('aria-busy')) return;
      const branch = link.classList.contains('scope-branch');
      const existing = link.closest('.scope-row')?.nextElementSibling;
      if (branch && existing?.classList.contains('scope-children')) {
        existing.hidden = !existing.hidden;
        link.setAttribute('aria-expanded', String(!existing.hidden));
        return;
      }
      link.setAttribute('aria-busy', 'true');
      try {
        const response = await fetch(link.href, {headers: {'HX-Request': 'true'}, signal});
        if (!response.ok) throw new Error('Scope listing failed');
        const page = new DOMParser().parseFromString(await response.text(), 'text/html');
        const panel = page.querySelector(link.hasAttribute('data-project-more') ? '[data-scope-projects]' : '[data-scope-tree]');
        if (!panel || page.querySelector('[data-storage-key]')?.dataset.storageKey !== key) throw new Error('Missing scope list');
        panel.querySelector('h2')?.remove();
        if (branch) {
          const nested = document.createElement('div');
          nested.className = 'scope-children';
          nested.append(...panel.children);
          link.closest('.scope-row').after(nested);
          link.setAttribute('aria-expanded', 'true');
          htmx.process(nested);
        } else {
          const rows = [...panel.children];
          link.replaceWith(...rows);
          rows.forEach(row => htmx.process(row));
        }
        paint();
      } catch {
        if (!signal.aborted) failure.hidden = false;
      } finally { link.removeAttribute('aria-busy'); }
    }, {capture: true, signal});

    form.addEventListener('htmx:beforeRequest', event => {
      navigation = event.detail.xhr;
      error.hidden = true;
    }, {signal});
    form.addEventListener('htmx:afterRequest', event => {
      const {xhr, failed, requestConfig} = event.detail;
      if (xhr !== navigation || (!failed && xhr.status !== 0 && xhr.status !== 204)) return;
      const requested = requestConfig.parameters.scope || '';
      if (!component.isConnected || requested === current || picker.getValue() !== requested) return;
      const title = value => picker.options[value]?.display_title || value || t.scope_none;
      const labels = {requested: title(requested), current: title(current)};
      report(t.scope_switch_failed.replace(/\{(requested|current)\}/g, (_, name) => labels[name]));
      picker.setValue(current, true);
    }, {signal});
    root.addEventListener('htmx:beforeSwap', event => {
      if (event.detail.shouldSwap && event.detail.target.contains(component)) picker.blur();
    }, {signal});
    component.addEventListener('htmx:beforeCleanupElement', event => {
      if (event.detail.elt === component) { controller.abort(); picker.destroy(); }
    });
  }
  window.mountScopeNavigation = mount;
})();
