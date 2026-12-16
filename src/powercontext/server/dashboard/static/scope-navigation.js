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
    const trigger = component.querySelector('[data-scope-trigger]');
    if (!trigger.hidden) return;
    const field = component.querySelector('#scope');
    const root = component.closest('#workspace');
    const form = component.closest('form');
    const current = field.value;
    const controller = new AbortController();
    const {signal} = controller;
    const error = component.querySelector('[data-scope-switch-error]');
    const failure = form.querySelector('[data-scope-error]');
    const hub = root.querySelector('.scope-hub');
    const pins = root.querySelector('[data-scope-pins]');
    const fold = root.querySelector('[data-fold-pins]');
    const more = root.querySelector('[data-all-pins]');
    const catalog = new Map();
    const storage = shortcuts('powercontext.scopes.v1.' + key, () => report(t.scope_pin_error));
    const {state} = storage;
    const dialog = root.querySelector('#scope-switcher');
    const find = selector => dialog.querySelector(selector);
    const input = find('#scope-find');
    const direct = find('[data-scope-direct]');
    const status = find('[data-switch-status]');
    const hits = find('[data-scope-hits]');
    const panel = find('[data-tree-panel]');
    const order = find('[data-project-order]');
    const sections = [...dialog.querySelectorAll('[data-section]')];
    const tree = window.mountScopeTree(dialog, {current, t, options, choose, pin, report, star});
    let navigation, timer, section, projects, active, ready;
    let version = 0;
    let advanceFrom;
    let projectScroll = 0;
    let projectOrder = order.value;

    function report(message) {
      const target = dialog.open ? status : error;
      target.textContent = message;
      target.hidden = false;
    }

    async function options(params) {
      const response = await fetch('/dashboard/scope-options?' + new URLSearchParams(params), {signal});
      if (!response.ok) throw new Error('Scope discovery failed');
      const page = await response.json();
      if (page.storage_key !== key) throw new Error('Dashboard identity changed');
      if (signal.aborted) throw signal.reason;
      for (const item of page.items) catalog.set(item.scope_id, item);
      return page;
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
      const pinned = state.pins.includes(id);
      node.hidden = !catalog.has(id);
      node.setAttribute('aria-pressed', String(pinned));
      node.title = pinned ? t.scope_unpin : t.scope_pin;
      node.setAttribute('aria-label', node.title + ' ' + (catalog.get(id)?.title || ''));
    }

    function star(item) {
      const node = button('', 'scope-star');
      node.dataset.pin = item.scope_id;
      paintStar(node);
      return node;
    }

    function choice(item, mode, duplicate = false) {
      const row = document.createElement('div');
      const id = item.scope_id;
      const shortcut = mode === 'sidebar';
      const primary = mode === 'primary';
      row.className = shortcut ? 'scope-shortcut' : 'scope-choice';
      const target = button('', 'scope-target');
      target.dataset.kind = item.kind || 'independent';
      target.title = (item.path || [item.title]).join(' / ');
      target.setAttribute('aria-pressed', String(id === current));
      if (!shortcut) {
        row.dataset.scopeId = id;
        target.dataset.choose = id;
      }
      target.onclick = () => choose(id);
      const name = document.createElement('span');
      name.textContent = item.title;
      const parent = item.path?.slice(0, -1);
      const detail = parent?.length ? (shortcut ? parent.slice(-2) : parent).join(' / ') : t['scope_' + item.kind];
      if (detail && mode !== 'project' && (!shortcut || duplicate)) {
        const label = document.createElement('small');
        label.textContent = detail;
        if (primary) name.prepend(label);
        else name.append(label);
      }
      target.append(name);
      if (item.read_only) {
        const read = document.createElement('small');
        read.className = 'scope-read';
        read.textContent = t.scope_read_only;
        target.append(read);
      }
      row.append(target);
      if (!shortcut && item.kind === 'independent') {
        const locate = button(t.scope_locate, 'scope-locate');
        locate.dataset.locate = id;
        locate.setAttribute('aria-label', t.scope_locate + ' ' + target.title);
        row.append(locate);
      }
      row.append(star(item));
      return row;
    }

    function pinned() {
      return state.pins.map(id => catalog.get(id)).filter(Boolean);
    }

    function paint() {
      const items = pinned();
      hub.hidden = !items.length;
      fold.setAttribute('aria-expanded', String(!pins.hidden));
      fold.querySelector('span').textContent = items.length;
      more.hidden = items.length <= 3;
      pins.replaceChildren(...items.slice(0, 3).map(item =>
        choice(item, 'sidebar', items.some(other => other !== item && other.title === item.title))
      ));
      root.querySelectorAll('[data-pin]').forEach(paintStar);
      find('[data-section=pins]').hidden = !items.length;
    }

    function pin(id) {
      if (state.pins.includes(id)) state.pins = state.pins.filter(value => value !== id);
      else if (state.pins.length >= 40) { report(t.scope_pin_limit); return; }
      else {
        state.pins.unshift(id);
        pins.hidden = false;
      }
      storage.save(true);
      paint();
      if (dialog.open && section === 'pins' && !input.value.trim()) {
        if (!pinned().length) setSection();
        else {
          const offset = hits.scrollTop;
          showList({items: pinned()}, 'pins');
          hits.scrollTop = offset;
        }
      }
    }

    async function restore() {
      const ids = [...new Set([current, ...state.pins, ...state.recent].filter(Boolean))];
      if (!ids.length) return;
      const result = await options(ids.map(id => ['shortcut', id]));
      const allowed = new Set(result.items.map(item => item.scope_id));
      for (const field of ['pins', 'recent']) {
        state[field] = state[field].filter(id => !ids.includes(id) || allowed.has(id));
      }
      if (allowed.has(current)) {
        const item = catalog.get(current);
        trigger.querySelector('strong').textContent = title(item);
        trigger.title = item.display_title;
        find('.scope-id [data-current-path]').textContent = item.display_title;
        const kind = trigger.querySelector('.scope-kind');
        kind.hidden = false;
        kind.dataset.kind = item.kind;
        kind.textContent = t['scope_' + item.kind];
        trigger.querySelector('.scope-read').hidden = !item.read_only;
        state.recent = [current, ...state.recent.filter(id => id !== current)].slice(0, 6);
      }
      storage.save(false);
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
      order.hidden = mode !== 'project';
      find('[data-tree-tools]').hidden = !hierarchy;
      find('[data-list-keys]').hidden = hierarchy;
      find('[data-tree-keys]').hidden = !hierarchy;
      panel.hidden = !hierarchy;
      hits.hidden = hierarchy;
      hits.replaceChildren();
      hits.onscroll = null;
      status.hidden = true;
      for (const tab of sections) tab.setAttribute('aria-pressed', String(tab.dataset.section === mode));
    }

    function showList(page, mode) {
      display(mode);
      const rows = page.items.map(item => choice(item, mode));
      hits.replaceChildren(...rows);
      hits.scrollTop = 0;
      if (!rows.length && direct.hidden) report(t.scope_no_match);
      if (mode === 'search') highlight(rows[0]?.querySelector('[data-choose]'));
      if (mode === 'pins') return;

      const next = button(t.scope_more, 'scope-load');
      next.hidden = !page.next_cursor;
      hits.append(next);
      if (mode === 'project') {
        order.value = projectOrder;
        hits.scrollTop = projectScroll;
      }

      async function appendPage() {
        if (!page.next_cursor || next.disabled) return;
        const request = version;
        const focused = document.activeElement === next;
        next.disabled = true;
        next.textContent = t.loading;
        const params = listParams(mode);
        params.set('cursor', page.next_cursor);
        try {
          const result = await options(params);
          if (request !== version || !next.isConnected) return;
          const extra = result.items.map(item => choice(item, mode));
          page.items.push(...result.items);
          page.next_cursor = result.next_cursor;
          next.before(...extra);
          next.hidden = !page.next_cursor;
          next.textContent = t.scope_more;
          const first = extra[0]?.querySelector('[data-choose]');
          if (focused && document.activeElement === document.body) first?.focus();
          if (advanceFrom && active === advanceFrom && document.activeElement === input) highlight(first);
        } catch {
          if (request === version) next.textContent = t.retry;
        } finally {
          next.disabled = false;
        }
      }
      next.onclick = appendPage;
      hits.onscroll = () => {
        if (mode === 'project') projectScroll = hits.scrollTop;
        if (hits.scrollTop > 0 && hits.scrollHeight - hits.scrollTop - hits.clientHeight < 48) appendPage();
      };
    }

    function listParams(mode) {
      if (mode === 'search') return new URLSearchParams({query: input.value.trim()});
      const params = new URLSearchParams({group: 'project'});
      if (order.value === 'recent') {
        for (const id of state.recent) params.append('recent', id);
      }
      return params;
    }

    async function loadPage(mode) {
      const request = ++version;
      const params = listParams(mode);
      display(mode);
      report(t.loading);
      try {
        const page = await options(params);
        if (version !== request) return;
        if (mode === 'project') {
          projects = page;
          projectScroll = 0;
          projectOrder = order.value;
        }
        showList(page, mode);
      } catch {
        if (version === request) report(t.scope_list_unavailable);
      }
    }

    function setSection(key) {
      ++version;
      clearTimeout(timer);
      input.value = '';
      const available = sections.filter(tab => !tab.hidden).map(tab => tab.dataset.section);
      section = available.includes(key) ? key : available[0];
      if (section === 'project') showList(projects, section);
      else if (section === 'pins') showList({items: pinned()}, section);
      else {
        display(section);
        if (!section && direct.hidden) report(t.scope_no_match);
      }
      input.focus({preventScroll: true});
    }

    async function locate(id, focus = true) {
      const request = ++version;
      try {
        await ready;
        if (request !== version) return;
        const result = await options({locate: id});
        if (version !== request) return;
        if (result.items.at(-1)?.scope_id !== id) { report(t.scope_no_match); return; }
        setSection('independent');
        tree.reveal(result.items, focus);
      } catch {
        if (version === request) report(t.scope_list_unavailable);
      }
    }

    const restored = restore().catch(() => { if (!signal.aborted) failure.hidden = false; });

    async function loadSections() {
      await restored;
      const [primary, first, roots] = await Promise.all([
        options({group: 'primary'}), options(listParams('project')), options({group: 'independent'}),
      ]);
      return {primary, first, roots};
    }

    async function open(requested) {
      const request = ++version;
      dialog.showModal();
      input.value = '';
      input.focus();
      if (projects) {
        setSection(requested || section || catalog.get(current)?.kind);
        return;
      }
      direct.replaceChildren();
      display();
      report(t.loading);
      // Typing may supersede the initial view, but locating a search hit still needs the root page.
      const pending = loadSections();
      ready = pending;
      try {
        const {primary, first, roots} = await pending;
        if (pending !== ready) return;
        projects = first;
        const initial = catalog.get(current);
        primary.items.sort((a, b) => a.kind.localeCompare(b.kind));
        direct.replaceChildren(...primary.items.map(item => choice(item, 'primary')));
        if (primary.items.some(item => item.kind === 'team')) input.placeholder = t.scope_find_all;
        find('[data-section=project]').hidden = !projects.items.length;
        find('[data-section=independent]').hidden = !roots.items.length;
        tree.reset(roots);
        find('[data-tree-tools] [data-locate]').hidden = initial?.kind !== 'independent';
        if (request !== version) return;
        setSection(requested || initial?.kind);
        if (section === 'independent' && initial?.kind === 'independent') {
          if (initial.path.length > 1 || !roots.items.some(item => item.scope_id === current)) locate(current, false);
          else tree.reveal([initial], false);
        }
      } catch {
        if (version === request) report(t.scope_list_unavailable);
      }
    }

    trigger.hidden = false;
    trigger.onclick = () => open();
    more.onclick = () => open('pins');
    fold.onclick = () => { pins.hidden = !pins.hidden; paint(); };
    paint();

    root.addEventListener('click', event => {
      const toggle = event.target.closest('[data-pin]');
      if (!toggle) return;
      event.stopPropagation();
      const id = toggle.dataset.pin;
      pin(id);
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
      if (target.dataset.section) setSection(target.dataset.section);
      if (target.dataset.locate) locate(target.dataset.locate);
      if (target.hasAttribute('data-clear-query')) clearSearch();
    };
    dialog.onclose = () => {
      if (dialog.open) return;
      ++version;
      clearTimeout(timer);
      if (!projects) ready = null;
      const details = find('.scope-id');
      if (details) details.open = false;
    };
    order.onchange = () => loadPage('project');
    async function clearSearch() {
      const request = ++version;
      clearTimeout(timer);
      input.value = '';
      try {
        await ready;
        if (version === request) setSection(section);
      } catch {
        if (version === request) report(t.scope_list_unavailable);
      }
    }
    input.oninput = () => {
      ++version;
      clearTimeout(timer);
      if (!input.value.trim()) { clearSearch(); return; }
      display('search');
      report(t.loading);
      timer = setTimeout(() => loadPage('search'), 180);
    };
    input.onkeydown = event => {
      if (event.isComposing) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        dialog.close();
      } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        if (!panel.hidden) { tree.focus(); return; }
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
