/* Copyright (c) 2026 OceanBase.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
(() => {
  const groups = new Map();
  let controlCount = 0;
  const key = root => JSON.stringify([root.dataset.scope, root.dataset.artifact, root.dataset.revision]);
  const roots = group => [...document.querySelectorAll('[data-startup-root]')].filter(root => key(root) === group.key);
  function prepare(root) {
    const open = root.querySelector('[data-startup-open]');
    const panel = root.querySelector('[data-startup-confirm]');
    if (!open || !panel) return;
    if (!panel.id) panel.id = `startup-confirm-${++controlCount}`;
    open.setAttribute('aria-controls', panel.id);
    open.setAttribute('aria-expanded', panel.hidden ? 'false' : 'true');
  }
  function setOpen(root, opening) {
    const group = groupFor(root);
    for (const member of roots(group)) {
      const form = member.querySelector('[data-startup-confirm]');
      const open = member.querySelector('[data-startup-open]');
      if (!form || !open) continue;
      form.hidden = !opening;
      open.hidden = opening;
      open.setAttribute('aria-expanded', opening ? 'true' : 'false');
    }
  }
  function groupFor(root) {
    const id = key(root);
    let group = groups.get(id);
    if (group) group.members = group.members.filter(member => member.isConnected);
    if (!group || !group.members.length) {
      group = {key: id, sequence: 0, busy: false, members: []};
      groups.set(id, group);
    }
    if (!group.members.includes(root)) group.members.push(root);
    return group;
  }
  async function request(root, form) {
    const group = groupFor(root);
    if (group.busy) return;
    const sequence = ++group.sequence;
    const members = roots(group);
    let ownsFocus = members.some(member => member.contains(document.activeElement));
    if (form) group.busy = true;
    for (const member of members) {
      for (const control of member.querySelectorAll('button')) control.disabled = true;
    }
    const current = () => groups.get(group.key) === group && sequence === group.sequence &&
      members.some(member => member.isConnected);
    const trackFocus = event => {
      ownsFocus = roots(group).some(member => member.contains(event.target));
    };
    const restoreFocus = () => {
      if (!ownsFocus) return;
      const visible = roots(group).find(member => member.getClientRects().length);
      const feedback = visible?.querySelector('[data-startup-feedback], [role="alert"]') || visible?.querySelector('[role="status"]');
      if (feedback) {
        feedback.tabIndex = -1;
        feedback.focus({preventScroll: true});
      }
    };
    // Disabling the initiating button may blur it. Track subsequent user moves,
    // so a delayed response cannot pull focus back from another part of the page.
    document.addEventListener('focusin', trackFocus);
    document.addEventListener('pointerdown', trackFocus);
    try {
      const response = await fetch(root.dataset.url, {
        method: form ? 'POST' : 'GET', credentials: 'same-origin', cache: 'no-store',
        body: form ? new URLSearchParams(new FormData(form)) : undefined,
        signal: AbortSignal.timeout(25000)
      });
      const html = await response.text();
      if (!current()) return;
      if (response.status === 401 || response.headers.get('X-Startup-Login') === '1') {
        // Reload the current safe GET; the existing login flow preserves navigation.
        location.reload();
        return;
      }
      if (response.headers.get('X-Startup-HTML') !== '1') throw new Error('invalid response');
      const fragment = document.createElement('template');
      fragment.innerHTML = html;
      if (fragment.content.children.length !== 1 || !fragment.content.firstElementChild.matches('[data-startup-panel]')) {
        throw new Error('invalid fragment');
      }
      for (const member of roots(group)) {
        member.replaceChildren(fragment.content.cloneNode(true));
        prepare(member);
      }
      restoreFocus();
    } catch (_) {
      if (!current()) return;
      // Never re-enable a confirmation whose write outcome is unknown.
      for (const member of roots(group)) {
        member.replaceChildren();
        const section = document.createElement('section');
        section.className = 'card mb-4';
        section.setAttribute('data-startup-panel', '');
        const body = document.createElement('div');
        body.className = 'card-body';
        const message = document.createElement('p');
        message.className = 'alert alert-warning mb-2';
        message.setAttribute('role', 'alert');
        message.setAttribute('data-startup-feedback', '');
        message.tabIndex = -1;
        message.textContent = root.dataset.recovery;
        const reload = document.createElement('button');
        reload.type = 'button'; reload.className = 'btn btn-sm';
        reload.dataset.startupReload = ''; reload.textContent = root.dataset.reloadLabel;
        body.append(message, reload);
        section.append(body);
        member.append(section);
      }
      restoreFocus();
    } finally {
      document.removeEventListener('focusin', trackFocus);
      document.removeEventListener('pointerdown', trackFocus);
      if (sequence === group.sequence) group.busy = false;
    }
  }
  function initialize() {
    // Detached displays cannot receive responses and must not accumulate DOM references.
    for (const [id, group] of groups) {
      group.members = group.members.filter(member => member.isConnected);
      if (!group.members.length) groups.delete(id);
    }
    const pending = new Map();
    for (const root of document.querySelectorAll('[data-startup-root]')) {
      if (root.dataset.initialized) continue;
      root.dataset.initialized = 'true';
      prepare(root);
      groupFor(root);
      pending.set(key(root), root);
    }
    for (const root of pending.values()) request(root);
  }
  document.addEventListener('click', event => {
    const control = event.target.closest('[data-startup-open],[data-startup-cancel],[data-startup-reload],[data-startup-current]');
    if (!control) return;
    const root = control.closest('[data-startup-root]');
    if (control.hasAttribute('data-startup-current')) {
      event.preventDefault(); location.assign(control.href); return;
    }
    if (control.hasAttribute('data-startup-reload')) { request(root); return; }
    const opening = control.hasAttribute('data-startup-open');
    setOpen(root, opening);
    (opening ? root.querySelector('[data-startup-confirm] button') : root.querySelector('[data-startup-open]'))?.focus();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') event.target.closest('[data-startup-root]')?.querySelector('[data-startup-cancel]')?.click();
  });
  document.addEventListener('submit', event => {
    if (!event.target.matches('[data-startup-form]')) return;
    event.preventDefault(); request(event.target.closest('[data-startup-root]'), event.target);
  });
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:load', initialize);
})();
