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

import './vendor/wa-tree.js';

export function mountScopeTree(tree, roots, {current, t, options, choose, pin, report, fillRow}) {
  const nodes = new Map();

  function treeItem(item) {
    const entry = document.createElement('wa-tree-item');
    entry.dataset.scopeId = item.scope_id;
    entry.dataset.title = item.title;
    entry.lazy = !!item.has_children;
    entry.selected = item.scope_id === current;
    entry.setAttribute('aria-keyshortcuts', 'P');
    const status = [entry.selected && t.scope_current, item.read_only && t.scope_read_only].filter(Boolean);
    entry.setAttribute('aria-label', [item.title, ...status].join(' · '));
    const line = fillRow(item, 'line');
    line.title = item.display_title;
    if (item.path?.length > 1) {
      const parent = document.createElement('small');
      parent.className = 'scope-parent text-secondary text-truncate';
      parent.textContent = t.parent_scope + ' · ' + item.path.at(-2);
      line.querySelector('strong').append(parent);
    }
    entry.append(line);
    nodes.set(item.scope_id, entry);
    return entry;
  }

  function more(parent, cursor) {
    const entry = document.createElement('wa-tree-item');
    entry.dataset.more = cursor;
    entry.textContent = t.scope_more + ' · ' + (parent.dataset.title || t.scope_independent);
    return entry;
  }

  function append(parent, page) {
    const rows = page.items.filter(item => !nodes.has(item.scope_id)).map(treeItem);
    if (page.next_cursor) rows.push(more(parent, page.next_cursor));
    parent.append(...rows);
    return rows[0];
  }

  async function load(parent, button) {
    if (parent.hasAttribute('data-pending')) return;
    parent.dataset.pending = '';
    const params = {group: 'independent'};
    if (parent !== tree) params.branch = parent.dataset.scopeId;
    if (button?.dataset.more) params.cursor = button.dataset.more;
    try {
      const page = await options(params);
      button?.remove();
      const first = append(parent, page);
      if (parent !== tree && !parent.querySelector('wa-tree-item')) parent.expanded = false;
      if (button) (first || parent).focus();
    } catch {
      if (!tree.isConnected) return;
      const retry = button || more(parent, '');
      retry.textContent = t.retry;
      if (!button) parent.append(retry);
      report(t.scope_list_unavailable);
    } finally {
      if (parent !== tree) {
        parent.lazy = false;
        parent.loading = false;
      }
      delete parent.dataset.pending;
    }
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
  append(tree, roots);

  // A search hit can be beyond the first page. Insert its readable path without losing any sibling cursor.
  return function reveal({items, children}, focus) {
    let parent = tree;
    for (const item of items) {
      if (parent !== tree) {
        if (parent.lazy && !parent.hasAttribute('data-pending')) {
          parent.lazy = false;
          const page = children[parent.dataset.scopeId];
          if (page) append(parent, page);
          else parent.append(more(parent, ''));
        }
        parent.expanded = true;
      }
      const entry = nodes.get(item.scope_id) || treeItem(item);
      if (!entry.isConnected) parent.prepend(entry);
      parent = entry;
    }
    requestAnimationFrame(() => {
      if (!parent.offsetWidth) return;
      if (focus) parent.focus({preventScroll: true});
      parent.firstElementChild?.scrollIntoView({block: 'nearest'});
    });
  };
}
