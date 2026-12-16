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

window.mountScopeTree = function (dialog, {current, t, options, choose, pin, report, star}) {
  const panel = dialog.querySelector('[data-tree-panel]');
  const tree = panel.querySelector('wa-tree');
  const context = panel.querySelector('.scope-tree-path');
  const fold = dialog.querySelector('[data-fold-tree]');
  const nodes = new Map();

  function treeItem(item) {
    const entry = document.createElement('wa-tree-item');
    const id = item.scope_id;
    entry.dataset.scopeId = id;
    entry.lazy = !!item.has_children;
    entry.selected = id === current;
    entry.setAttribute('aria-keyshortcuts', 'P');
    entry.dataset.title = item.title;
    const line = document.createElement('span');
    line.className = 'scope-line';
    const name = document.createElement('strong');
    name.textContent = item.title;
    line.title = (item.path || [item.title]).join(' / ');
    line.append(name);
    if (item.path?.length > 1) {
      const parent = document.createElement('small');
      parent.className = 'scope-parent';
      parent.textContent = t.parent_scope + ' · ' + item.path.at(-2);
      name.append(parent);
    }
    const status = [entry.selected && t.scope_current, item.read_only && t.scope_read_only].filter(Boolean);
    if (item.read_only) {
      const detail = document.createElement('small');
      detail.className = 'scope-read';
      detail.textContent = t.scope_read_only;
      line.append(detail);
    }
    entry.setAttribute('aria-label', [item.title, ...status].join(' · '));
    const toggle = star(item);
    toggle.tabIndex = -1;
    line.append(toggle);
    entry.append(line);
    nodes.set(id, entry);
    return entry;
  }

  function more(parent, cursor) {
    const entry = document.createElement('wa-tree-item');
    entry.dataset.more = cursor;
    entry.textContent = t.scope_more + ' · ' + (parent.dataset.title || t.scope_independent);
    return entry;
  }

  function syncFold() {
    fold.hidden = !tree.querySelector('wa-tree-item[aria-expanded], wa-tree-item[lazy]');
    fold.textContent = tree.querySelector('[expanded]') ? t.scope_collapse : t.scope_expand;
  }

  function append(parent, page) {
    const rows = page.items.filter(item => !nodes.has(item.scope_id)).map(treeItem);
    if (page.next_cursor) rows.push(more(parent, page.next_cursor));
    parent.append(...rows);
    requestAnimationFrame(syncFold);
    return rows[0];
  }

  async function load(parent, button, focus = true) {
    if (parent.hasAttribute('data-pending')) return;
    parent.dataset.pending = '';
    const params = {group: 'independent'};
    if (parent !== tree) params.branch = parent.dataset.scopeId;
    if (button?.dataset.more) params.cursor = button.dataset.more;
    try {
      const page = await options(params);
      if (!panel.contains(parent)) return;
      button?.remove();
      const first = append(parent, page);
      if (parent !== tree) {
        parent.lazy = false;
        parent.loading = false;
        if (!parent.expanded || !parent.querySelector('wa-tree-item')) parent.expanded = false;
      }
      if (button && focus) (first || parent).focus();
    } catch {
      if (!panel.contains(parent)) return;
      const retry = button || more(parent, '');
      retry.textContent = t.retry;
      if (!button) {
        parent.append(retry);
        parent.lazy = false;
      }
      report(t.scope_list_unavailable);
    } finally {
      delete parent.dataset.pending;
    }
  }

  function path() {
    const top = panel.getBoundingClientRect().top + 30;
    const first = panel.scrollTop > 20 && [...tree.querySelectorAll('.scope-line')].find(line =>
      line.getBoundingClientRect().bottom > top
    );
    const parent = first && first.parentElement.parentElement;
    context.textContent = parent?.querySelector?.(':scope > .scope-line')?.title || '';
    context.hidden = !context.textContent;
  }

  function position(entry, focus) {
    requestAnimationFrame(() => {
      if (!entry?.isConnected || panel.hidden || !dialog.open) return;
      if (focus) entry.focus({preventScroll: true});
      entry.firstElementChild?.scrollIntoView({block: 'nearest'});
      path();
    });
  }

  // Insert only the authorized path, even if the selected item is several pages away.
  // Sibling pages still begin at their original cursor and skip already inserted IDs.
  function reveal(items, focus = true) {
    let parent = tree;
    const nearby = [];
    for (const item of items) {
      const entry = nodes.get(item.scope_id) || treeItem(item);
      if (!entry.isConnected) parent.prepend(entry);
      if (parent !== tree) {
        if (parent.lazy) {
          parent.lazy = false;
          const button = more(parent, '');
          parent.append(button);
          nearby.push([parent, button]);
        }
        parent.expanded = true;
      }
      parent = entry;
    }
    // Show siblings and cousins immediately without loading a page per ancestor.
    for (const [branch, button] of nearby.slice(-2)) load(branch, button, false);
    if (parent !== tree) position(parent, focus);
  }

  tree.addEventListener('wa-lazy-load', event => load(event.target));
  tree.addEventListener('wa-selection-change', event => {
    const entry = event.detail.selection[0];
    if (!entry || !tree.contains(entry)) return;
    entry.selected = false;
    if (nodes.has(current)) nodes.get(current).selected = true;
    if ('more' in entry.dataset) load(entry.parentElement, entry);
    else choose(entry.dataset.scopeId);
  });
  tree.addEventListener('keydown', event => {
    const id = event.target.dataset.scopeId;
    if (id && event.key.toLowerCase() === 'p' && !event.repeat && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      pin(id);
    }
  });
  tree.addEventListener('wa-expand', syncFold);
  tree.addEventListener('wa-collapse', syncFold);
  tree.addEventListener('wa-after-collapse', path);
  tree.addEventListener('focusin', event => {
    const line = event.target.querySelector(':scope > .scope-line');
    if (line && line.getBoundingClientRect().top < panel.getBoundingClientRect().top + context.offsetHeight) {
      line.scrollIntoView({block: 'start'});
    }
  });
  panel.onscroll = path;
  fold.onclick = () => {
    const collapse = tree.querySelector('[expanded]');
    for (const entry of tree.querySelectorAll(collapse ? '[expanded]' : ':scope > wa-tree-item[aria-expanded]')) {
      entry.expanded = !collapse;
    }
    panel.scrollTop = 0;
  };
  return {
    reset(page) {
      nodes.clear();
      tree.replaceChildren();
      context.hidden = true;
      append(tree, page);
    },
    reveal,
    focus() { tree.focus(); },
  };
};
