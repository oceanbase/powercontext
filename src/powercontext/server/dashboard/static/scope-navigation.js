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

  // Keep only the last initial page and location in this tab across HTMX swaps.
  const reads = new Map();

  function mount(component, key, t) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => mount(component, key, t), {once: true});
      return;
    }
    const root = component.closest('#workspace');
    const trigger = component.querySelector('[data-scope-trigger]');
    if (!component.isConnected || !trigger.hidden) return;
    const form = component.closest('form');
    const field = component.querySelector('#scope');
    const current = field.value;
    const controller = new AbortController();
    const {signal} = controller;
    const dialog = root.querySelector('#scope-switcher');
    const find = selector => dialog.querySelector(selector);
    const input = find('#scope-find');
    const defaultPlaceholder = input.placeholder;
    const direct = find('[data-scope-direct]');
    const status = find('[data-switch-status]');
    const error = component.querySelector('[data-scope-switch-error]');
    const hits = find('[data-scope-hits]');
    const panel = find('[data-tree-panel]');
    const hub = root.querySelector('.scope-hub');
    const more = hub.querySelector('[data-all-pins]');
    const tabs = [...dialog.querySelectorAll('[data-section]')];
    const catalog = new Map();
    let navigation, timer, section, initial, active, advanceFrom, tree;
    let version = 0;
    let projectScroll = 0;
    let located = false;

    function report(message) {
      const target = dialog.open ? status : error;
      target.textContent = message;
      target.hidden = false;
    }

    async function options(params) {
      const query = new URLSearchParams(params);
      const slot = query.has('locate') ? 'locate' : query.get('group') === 'initial' ? 'initial' : null;
      const url = '/dashboard/scope-options?' + query;
      const cached = reads.get(slot);
      if (cached && cached.url === url && cached.page.storage_key === key && cached.expires > Date.now()) {
        return structuredClone(cached.page);
      }
      const response = await fetch(url, {signal});
      if (!response.ok) throw new Error('Scope discovery failed');
      const page = await response.json();
      signal.throwIfAborted();
      if (page.storage_key !== key) throw new Error('Dashboard identity changed');
      // Pagination mutates the displayed items and cursor.
      if (slot) reads.set(slot, {url, page: structuredClone(page), expires: Date.now() + 30_000});
      return page;
    }

    // Persist only IDs. Resolve every label under the current identity before displaying it.
    const storageKey = 'powercontext.scopes.v1.' + key;
    let pins = [], recent = [];
    const pinned = () => pins.map(id => catalog.get(id)).filter(Boolean);

    function savedScopes() {
      let saved;
      try { saved = JSON.parse(localStorage.getItem(storageKey)); }
      catch { return {pins, recent}; }
      const ids = (field, limit) => Array.isArray(saved?.[field])
        ? [...new Set(saved[field].filter(id => typeof id === 'string' && id && id.length <= 256))].slice(0, limit) : [];
      return {pins: ids('pins', 40), recent: ids('recent', 6)};
    }

    function updateSaved(edit, interactive = false) {
      function update() {
        const state = savedScopes();
        edit(state);
        pins = state.pins;
        try { localStorage.setItem(storageKey, JSON.stringify(state)); }
        catch { if (interactive) report(t.scope_pin_error); }
      }
      // Serialize only the read-modify-write, never a network request.
      return navigator.locks ? navigator.locks.request(storageKey, update) : update();
    }

    function title(item) {
      const path = item.path || [item.title];
      return path.length > 3 ? '… / ' + path.slice(-2).join(' / ') : path.join(' / ');
    }

    function choose(id) {
      dialog.close();
      if (id === current) return;
      field.value = id;
      field.dispatchEvent(new Event('change', {bubbles: true}));
    }

    function paintStar(node) {
      const id = node.dataset.pin;
      const selected = pins.includes(id);
      node.hidden = !catalog.has(id);
      node.setAttribute('aria-pressed', selected);
      node.title = selected ? t.scope_unpin : t.scope_pin;
      node.setAttribute('aria-label', node.title + ' ' + (catalog.get(id)?.title || ''));
    }

    function fillRow(item, template = 'row') {
      catalog.set(item.scope_id, item);
      const row = find('[data-scope-' + template + ']').content.firstElementChild.cloneNode(true);
      row.querySelector('strong').textContent = item.title;
      const star = row.querySelector('.scope-star');
      star.dataset.pin = item.scope_id;
      paintStar(star);
      return row;
    }

    function choice(item, mode) {
      const row = fillRow(item);
      const sidebar = mode === 'sidebar';
      const target = row.querySelector('.scope-target');
      const id = item.scope_id;
      if (sidebar) row.className = 'scope-shortcut';
      else row.dataset.scopeId = target.dataset.choose = id;
      target.dataset.kind = item.kind || 'independent';
      target.title = item.display_title;
      target.setAttribute('aria-pressed', id === current);
      target.onclick = () => choose(id);
      const detail = target.querySelector('span small');
      const parent = item.path?.slice(0, -1);
      if (mode === 'project' || (sidebar && !pinned().some(other => other !== item && other.title === item.title))) {
        detail.remove();
      } else {
        detail.textContent = parent?.length ? parent.join(' / ') : t['scope_' + target.dataset.kind];
        if (mode === 'primary') detail.parentNode.prepend(detail);
      }
      const locate = row.querySelector('.scope-locate');
      if (sidebar || item.kind !== 'independent') locate.remove();
      else {
        locate.dataset.locate = id;
        locate.setAttribute('aria-label', t.scope_locate + ' ' + target.title);
      }
      return row;
    }

    function paint() {
      const items = pinned();
      hub.hidden = find('[data-section=pins]').hidden = !items.length;
      hub.querySelector('summary span').textContent = items.length;
      more.hidden = items.length <= 3;
      hub.querySelector('[data-scope-pins]').replaceChildren(...items.slice(0, 3).map(item => choice(item, 'sidebar')));
      root.querySelectorAll('[data-pin]').forEach(paintStar);
    }

    async function pin(id) {
      // Apply the displayed action to the latest pins without changing this page's project cursor.
      await updateSaved(saved => {
        const next = saved.pins.filter(value => value !== id);
        if (!pins.includes(id)) {
          if (next.length >= 40) return report(t.scope_pin_limit);
          next.unshift(id);
          hub.open = true;
        }
        saved.pins = next;
      }, true);
      paint();
      if (dialog.open && section === 'pins' && !input.value.trim()) {
        if (pinned().length) showList({items: pinned()}, 'pins', hits.scrollTop);
        else browse();
      }
    }

    async function restore() {
      const saved = savedScopes();
      const shortcuts = [...new Set([current, ...saved.pins, ...saved.recent].filter(Boolean))];
      if (!shortcuts.length) return;
      const page = await options(shortcuts.map(id => ['shortcut', id]));
      for (const item of page.items) catalog.set(item.scope_id, item);
      const item = catalog.get(current);
      // Keep IDs added by other tabs while the shortcut request was in flight.
      await updateSaved(latest => {
        latest.pins = latest.pins.filter(id => !shortcuts.includes(id) || catalog.has(id));
        recent = latest.recent.filter(id =>
          id !== current && (!shortcuts.includes(id) || catalog.get(id)?.kind === 'project'));
        if (item?.kind === 'project') recent = [current, ...recent].slice(0, 6);
        latest.recent = recent;
      });
      if (item) {
        trigger.querySelector('strong').textContent = title(item);
        trigger.title = find('[data-current-path]').textContent = item.display_title;
        const kind = trigger.querySelector('.scope-kind');
        kind.hidden = false;
        kind.textContent = t['scope_' + item.kind];
      }
      paint();
    }

    function highlight(target) {
      active?.parentElement.classList.remove('highlight');
      active = target;
      advanceFrom = null;
      find('[data-scope-announce]').textContent = active?.title || '';
      active?.parentElement.classList.add('highlight');
      active?.scrollIntoView({block: 'nearest'});
    }

    function display(mode) {
      const searching = mode === 'search';
      const hierarchy = mode === 'independent';
      highlight();
      direct.hidden = searching || !direct.childElementCount;
      find('[data-scope-results]').hidden = !searching;
      find('[data-scope-browse]').hidden = searching || !mode;
      find('[data-scope-browse] [data-locate]').hidden = !hierarchy || catalog.get(current)?.kind !== 'independent';
      find('[data-list-keys]').hidden = hierarchy;
      find('[data-tree-keys]').hidden = !hierarchy;
      panel.hidden = !hierarchy;
      hits.hidden = hierarchy;
      hits.onscroll = null;
      hits.replaceChildren();
      status.hidden = true;
      for (const tab of tabs) {
        const selected = tab.dataset.section === mode;
        tab.classList.toggle('active', selected);
        tab.setAttribute('aria-pressed', selected);
      }
    }

    const projectParams = group => [['group', group], ...recent.map(id => ['recent', id])];

    function showList(page, mode, offset = 0) {
      display(mode);
      hits.append(...page.items.map(item => choice(item, mode)));
      if (!page.items.length && direct.hidden) report(t.scope_no_match);
      if (mode === 'search') highlight(hits.querySelector('[data-choose]'));
      const next = document.createElement('button');
      next.className = 'scope-load btn btn-ghost-primary w-100';
      next.textContent = t.scope_more;
      next.hidden = !page.next_cursor;
      hits.append(next);
      hits.scrollTop = offset;
      next.onclick = async () => {
        const focused = document.activeElement === next;
        next.disabled = true;
        next.textContent = t.loading;
        const params = new URLSearchParams(mode === 'project' ? projectParams('project') : {query: input.value.trim()});
        params.set('cursor', page.next_cursor);
        try {
          const result = await options(params);
          if (!next.isConnected) return;
          const rows = result.items.map(item => choice(item, mode));
          page.items.push(...result.items);
          page.next_cursor = result.next_cursor;
          next.before(...rows);
          next.hidden = !page.next_cursor;
          next.textContent = t.scope_more;
          const first = rows[0]?.querySelector('[data-choose]');
          if (focused && document.activeElement === document.body) first?.focus();
          if (advanceFrom && active === advanceFrom && document.activeElement === input) highlight(first);
        } catch {
          next.textContent = t.retry;
        } finally {
          next.disabled = false;
        }
      };
      hits.onscroll = () => {
        if (mode === 'project') projectScroll = hits.scrollTop;
        if (!next.hidden && hits.scrollTop > 0 && hits.scrollHeight - hits.scrollTop - hits.clientHeight < 48) next.click();
      };
    }

    function restoreFailed() {
      if (signal.aborted) return;
      reads.clear();
      form.querySelector('[data-scope-error]').hidden = false;
    }
    let restored = restore().catch(restoreFailed);

    async function loadSections() {
      await restored;
      const page = await options(projectParams('initial'));
      page.primary.sort((a, b) => a.kind.localeCompare(b.kind));
      direct.replaceChildren(...page.primary.map(item => choice(item, 'primary')));
      input.placeholder = page.primary.some(item => item.kind === 'team') ? t.scope_find_all : defaultPlaceholder;
      find('[data-section=project]').hidden = !page.items.length;
      find('[data-section=independent]').hidden = !page.roots.items.length;
      return page;
    }

    async function browse(requested, locate) {
      const request = ++version;
      clearTimeout(timer);
      input.value = '';
      input.focus({preventScroll: true});
      if (!initial) {
        display();
        report(t.loading);
        initial = loadSections().catch(error => { initial = null; throw error; });
      }
      try {
        const page = await initial;
        if (request !== version) return;
        const kind = catalog.get(current)?.kind;
        const available = tabs.filter(tab => !tab.hidden).map(tab => tab.dataset.section);
        const target = requested || section || kind;
        section = available.includes(target) ? target : available[0];
        if (section === 'project') return showList(page, section, projectScroll);
        if (section === 'pins') return showList({items: pinned()}, section);
        display(section);
        if (!section) {
          if (direct.hidden) report(t.scope_no_match);
          return;
        }
        const id = locate || (!located && kind === 'independent' ? current : null);
        if (!tree) {
          const element = find('wa-tree');
          tree = import('/dashboard/static/scope-tree.js').then(module => module.mountScopeTree(
            element, page.roots, {current, t, options, choose, pin, report, fillRow}
          )).catch(error => { tree = null; throw error; });
        }
        const needsPath = id && !page.roots.items.some(item => item.scope_id === id);
        if (needsPath || !find('wa-tree').childElementCount) report(t.loading);
        const [reveal, path] = await Promise.all([tree, needsPath ? options({locate: id}) : null]);
        if (request !== version) return;
        status.hidden = true;
        if (!id) return;
        if (path && path.items.at(-1)?.scope_id !== id) return report(t.scope_no_match);
        reveal(path || {items: [catalog.get(id)]}, !!locate);
        located = true;
      } catch {
        if (request === version && !signal.aborted) report(t.scope_list_unavailable);
      }
    }

    function open(requested) {
      // The rendered list and expanded branches share the initial read's lifetime.
      if (initial && reads.get('initial')?.expires <= Date.now()) {
        reads.clear();
        initial = tree = null;
        located = false;
        projectScroll = 0;
        direct.replaceChildren();
        const element = find('wa-tree');
        element.replaceWith(element.cloneNode(false));
        catalog.clear();
        paint();
        restored = restore().catch(restoreFailed);
      }
      dialog.showModal();
      browse(requested);
    }

    trigger.hidden = false;
    trigger.onclick = () => open();
    more.onclick = event => { event.preventDefault(); open('pins'); };
    root.addEventListener('click', event => {
      const toggle = event.target.closest('[data-pin]');
      if (!toggle) return;
      event.stopPropagation();
      pin(toggle.dataset.pin);
      toggle.closest('wa-tree-item')?.focus({preventScroll: true});
    }, {capture: true, signal});
    dialog.onclick = event => {
      const target = event.target.closest('button');
      if (event.target === dialog) {
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
      }
      if (!target) return;
      if (target.hasAttribute('data-scope-close')) dialog.close();
      if (target.dataset.choose === '') choose('');
      if (target.dataset.section) browse(target.dataset.section);
      if (target.dataset.locate) browse('independent', target.dataset.locate);
      if (target.hasAttribute('data-clear-query')) browse();
    };
    dialog.onclose = () => {
      if (dialog.open) return;
      ++version;
      clearTimeout(timer);
      find('.scope-id')?.removeAttribute('open');
    };
    input.oninput = () => {
      const query = input.value.trim();
      if (!query) return browse();
      const request = ++version;
      clearTimeout(timer);
      display('search');
      report(t.loading);
      timer = setTimeout(async () => {
        try {
          const page = await options({query});
          if (request === version) showList(page, 'search');
        } catch {
          if (request === version && !signal.aborted) report(t.scope_list_unavailable);
        }
      }, 180);
    };
    input.onkeydown = event => {
      if (event.isComposing) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        dialog.close();
      } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        if (!panel.hidden) { find('wa-tree').focus(); return; }
        const buttons = [...dialog.querySelectorAll('.scope-choice [data-choose]')].filter(node => node.offsetWidth);
        const down = event.key === 'ArrowDown';
        const index = buttons.indexOf(active);
        if (down && index >= 0 && index === buttons.length - 1) {
          const next = hits.querySelector('.scope-load:not([hidden])');
          if (next) {
            advanceFrom = active;
            next.click();
            return;
          }
        }
        if (buttons.length) highlight(buttons[index < 0 ? (down ? 0 : buttons.length - 1) :
          (index + (down ? 1 : -1) + buttons.length) % buttons.length]);
      } else if (event.key === 'Enter' && active) {
        event.preventDefault();
        active.click();
      }
    };
    document.addEventListener('keydown', event => {
      if (event.isComposing || !(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'k') return;
      if (!dialog.open && document.querySelector('dialog[open], .modal.show')) return;
      event.preventDefault();
      if (dialog.open) dialog.close();
      else open();
    }, {signal});

    form.addEventListener('htmx:beforeRequest', event => {
      navigation = event.detail.xhr;
      error.hidden = true;
    }, {signal});
    form.addEventListener('htmx:afterRequest', event => {
      const {xhr, failed, requestConfig} = event.detail;
      if (xhr !== navigation || (!failed && xhr.status !== 0 && xhr.status !== 204)) return;
      const requested = requestConfig.parameters.scope || '';
      if (!component.isConnected || requested === current || field.value !== requested) return;
      const label = id => {
        if (catalog.has(id)) return title(catalog.get(id));
        return id === current ? trigger.querySelector('strong').textContent : id || t.scope_none;
      };
      const labels = {requested: label(requested), current: label(current)};
      report(t.scope_switch_failed.replace(/\{(requested|current)\}/g, (_, name) => labels[name]));
      field.value = current;
    }, {signal});
    component.addEventListener('htmx:beforeCleanupElement', event => {
      if (event.detail.elt === component) {
        clearTimeout(timer);
        controller.abort();
      }
    });
  }
  window.mountScopeNavigation = mount;
})();
