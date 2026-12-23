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

'use strict';

const byId = id => document.getElementById(id);
const root = byId('account');
const labels = JSON.parse(byId('labels').textContent);
const page = root.dataset.page;
const statusBox = byId('status');

function announce(message, failed = false) {
  statusBox.textContent = message;
  statusBox.className = 'alert sticky-top ' + (failed ? 'alert-danger' : 'alert-success');
  statusBox.hidden = !message;
}

async function request(path, method = 'GET', body) {
  const headers = {};
  if (method !== 'GET' && root.dataset.csrf) headers['X-CSRF-Token'] = root.dataset.csrf;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    method, body: JSON.stringify(body), headers, credentials: 'same-origin', cache: 'no-store',
  });
  const result = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && method === 'GET' && page === 'account') location.replace('/dashboard/login');
    if (result?.error?.code === 'reauthentication_required') {
      byId('password').focus();
      throw new Error(labels.reauth);
    }
    if (response.status === 429) throw new Error(labels.throttled);
    if (response.status === 401) throw new Error(labels.failed);
    if (response.status === 403) throw new Error(page === 'account' ? labels.denied : labels.invalid);
    throw new Error(labels.error);
  }
  return result;
}

async function run(action, button) {
  if (button) button.disabled = true;
  announce('');
  try {
    await action();
  } catch (error) {
    announce(Object.values(labels).includes(error.message) ? error.message : labels.error, true);
  } finally {
    if (button) button.disabled = false;
  }
}

function submit(id, action) {
  const form = byId(id);
  form.addEventListener('submit', event => {
    event.preventDefault();
    run(() => action(Object.fromEntries(new FormData(form)), form), event.submitter);
  });
}

function element(tag, classes, ...children) {
  const node = document.createElement(tag);
  node.className = classes;
  node.append(...children);
  return node;
}

function button(label, action) {
  const node = element('button', 'btn btn-sm', label);
  node.type = 'button';
  node.addEventListener('click', () => run(action, node));
  return node;
}

function row(list, title, badge, ...buttons) {
  const heading = element('div', 'col d-flex align-items-center flex-wrap gap-2', element('strong', 'text-break', title));
  if (badge) heading.append(element('span', 'badge bg-blue-lt', badge));
  const header = element('div', 'row g-2 align-items-center', heading);
  if (buttons.length) {
    const width = buttons.length > 1 ? 'col-12 col-sm-auto' : 'col-auto';
    header.append(element('div', width + ' btn-list', ...buttons));
  }
  const item = element('div', 'list-group-item px-0', header);
  byId(list).append(item);
  return item;
}

function timestamps(...entries) {
  const grid = element('dl', 'row row-cols-1 row-cols-sm-3 g-2 mt-1 mb-0');
  for (const [label, value] of entries) {
    grid.append(element('div', 'col d-flex flex-sm-column justify-content-between gap-1',
      element('dt', 'datagrid-title mb-0', label), element('dd', 'mb-0', date(value))));
  }
  return grid;
}

function date(value) {
  return value ? new Date(value).toLocaleString(document.documentElement.lang) : '—';
}

async function memberships() {
  const [organizations, invitations] = await Promise.all([
    request('/v1/my/orgs'), request('/v1/my/org-membership-requests'),
  ]);
  byId('organizations').replaceChildren();
  const inviteForm = byId('invite');
  if (inviteForm) inviteForm.hidden = true;
  for (const org of organizations) {
    if (org.state !== 'active') continue;
    row('organizations', org.org_name, org.member_kind);
    if (inviteForm && org.member_kind === 'admin') {
      inviteForm.hidden = false;
      inviteForm.dataset.slug = org.org_slug;
    }
  }
  for (const invite of invitations) {
    const answer = async decision => {
      await request('/v1/my/org-membership-requests/' + encodeURIComponent(invite.org_slug) + '/' + decision, 'POST');
      location.reload();
    };
    row('organizations', invite.org_name, invite.state,
      button(labels.accept, () => answer('accept')), button(labels.reject, () => answer('reject')));
  }
  if (!byId('organizations').childElementCount) byId('organizations').textContent = labels.empty;
}

function revoke(path, id, refresh) {
  return button(labels.revoke, async () => {
    await request(path + encodeURIComponent(id), 'DELETE');
    await refresh();
  });
}

async function sessions() {
  const data = await request('/v1/my/sessions');
  byId('sessions').replaceChildren();
  for (const item of data) {
    const actions = item.current ? [] : [revoke('/v1/my/sessions/', item.session_id, sessions)];
    const entry = row('sessions', labels.created + ' ' + date(item.created_at), item.current && labels.current, ...actions);
    entry.append(timestamps(
      [labels.active, item.last_seen_at], [labels.idle, item.idle_expires_at], [labels.expires, item.absolute_expires_at],
    ));
  }
}

async function tokens() {
  const data = await request('/v1/my/tokens');
  byId('tokens').replaceChildren();
  if (!data.length) byId('tokens').textContent = labels.empty;
  for (const item of data) {
    const actions = item.revoked_at ? [] : [revoke('/v1/my/tokens/', item.token_id, tokens)];
    const entry = row('tokens', item.name, item.permission_profile, ...actions);
    if (item.description) entry.append(element('div', 'text-break mt-1', item.description));
    const scopes = item.resource_mode === 'selected' ? item.scope_ids.join(', ') : labels.all;
    entry.append(
      element('div', 'd-flex flex-wrap align-items-baseline gap-2 mt-1 text-secondary',
        element('span', 'font-monospace', item.selector),
        element('span', 'text-break', labels.resources + ' ', element('span', 'font-monospace', scopes))),
      timestamps([labels.created, item.created_at], [labels.active, item.last_used_at],
        item.revoked_at ? [labels.revoked, item.revoked_at] : [labels.expires, item.expires_at]),
    );
  }
}

function tokenScopePicker() {
  const choices = byId('choices');
  const options = scopePickerOptions(choices, undefined, '', result => {
    for (const item of result.items) item.display_title += ' · ' + item.scope_id;
  });
  const picker = new TomSelect(choices, {
    ...options,
    plugins: ['remove_button', 'virtual_scroll'],
    preload: 'focus',
    maxItems: Number(choices.dataset.limit),
    closeAfterSelect: true,
  });
  // The interactive combobox replaces the native list for assistive technology.
  choices.setAttribute('aria-hidden', 'true');
  return picker;
}

function manageAccount() {
  const dialog = byId('secret');
  const modal = tabler.Modal.getOrCreateInstance(dialog);
  const field = byId('value');
  function reveal(title, label, value, trigger) {
    byId('secret-title').textContent = title;
    byId('secret-label').textContent = label;
    field.value = value;
    dialog.addEventListener('hidden.bs.modal', () => trigger.focus(), {once: true});
    modal.show();
    field.select();
  }
  byId('copy').onclick = () => run(async () => {
    await navigator.clipboard.writeText(field.value);
    modal.hide();
  });
  dialog.addEventListener('hidden.bs.modal', () => { field.value = ''; });
  window.addEventListener('pagehide', () => modal.hide());
  submit('invite', async ({email}, form) => {
    const result = await request('/v1/orgs/' + encodeURIComponent(form.dataset.slug) + '/members/invite', 'POST',
      {email, org_member_kind: 'collaborator'});
    form.reset();
    if (result.invitation_code) {
      const link = location.origin + '/dashboard/join#code=' + encodeURIComponent(result.invitation_code);
      reveal(labels.inviteTitle, labels.invite, link, byId('invitee'));
    } else announce(labels.pending);
  });
  submit('change', async (data, form) => {
    await request('/v1/auth/password', 'PUT', {...data, revoke_tokens: Boolean(data.revoke_tokens)});
    form.reset();
    location.reload();
  });
  submit('reauth', async (data, form) => {
    await request('/v1/auth/reauthenticate', 'POST', data);
    form.reset();
    announce(labels.done);
  });
  const picker = tokenScopePicker();
  byId('resources').onchange = () => {
    byId('scopes').hidden = byId('scopes').disabled = byId('resources').value !== 'selected';
  };
  let pendingToken;
  submit('create-token', async (data, form) => {
    const scopes = data.resource_mode === 'selected' ? [...new Set(picker.getValue())].sort() : [];
    if (data.resource_mode === 'selected' && !scopes.length) throw new Error(labels.error);
    delete data.scope_id;
    const payload = {...data, expires_in_days: Number(data.expires_in_days), scope_ids: scopes};
    const signature = JSON.stringify(payload);
    // Reuse the key on an uncertain response, including a connection loss after commit.
    if (pendingToken?.signature !== signature) pendingToken = {signature, key: crypto.randomUUID()};
    const result = await request('/v1/my/tokens', 'POST', {...payload, idempotency_key: pendingToken.key});
    pendingToken = null;
    form.reset();
    picker.clear();
    byId('resources').onchange();
    if (result.token) reveal(labels.tokenTitle, labels.token, result.token, byId('token-name'));
    else announce(result.selector + ' · ' + labels.unavailable, true);
    await tokens();
  });
  for (const [id, path, refresh] of [
    ['revoke-others', '/v1/my/sessions/revoke-others', sessions],
    ['revoke-all', '/v1/my/tokens/revoke-all', tokens],
  ]) {
    byId(id).onclick = () => run(async () => {
      if (!confirm(labels.confirm)) return;
      await request(path, 'POST');
      await refresh();
    }, byId(id));
  }
  run(async () => {
    const {account} = await request('/v1/auth/session');
    byId('account-name').textContent = account.name;
    byId('email').textContent = account.email;
    await Promise.all([memberships(), sessions(), tokens()]);
  });
}

if (page === 'account') {
  manageAccount();
} else if (page === 'organizations') {
  run(memberships);
} else {
  // A replacement link opened in this tab may change only the fragment. Discard the previous form.
  window.addEventListener('hashchange', () => {
    if (new URLSearchParams(location.hash.slice(1)).has('code')) location.reload();
  });
  // The code stays out of the initial HTTP request, access logs, and subsequent navigation.
  const fragment = new URLSearchParams(location.hash.slice(1));
  byId('code').value = fragment.get('code') || '';
  history.replaceState(null, '', location.pathname + location.search);
  if (page === 'reset') {
    submit('reset', async (data, form) => {
      await request('/v1/auth/password/reset', 'POST', data);
      form.reset();
      if (root.dataset.dashboard === 'true') {
        location.replace('/dashboard/login');
      } else {
        form.hidden = true;
        announce(labels.resetDone);
      }
    });
  } else {
    let invitation;
    submit('preview', async ({code}) => {
      const info = await request('/dashboard/join', 'POST', {code});
      invitation = code;
      byId('organization').textContent = info.name;
      byId('email').value = info.email;
      byId('preview').hidden = true;
      byId('register').hidden = false;
      byId('name').focus();
    });
    submit('register', async ({new_password, name}, form) => {
      const result = await request('/v1/org-registration', 'POST', {
        invitation_code: invitation, password: new_password, name: name || undefined,
      });
      form.reset();
      location.replace('/dashboard/home?scope=' + encodeURIComponent(result.personal_scope_id));
    });
    if (byId('code').value) byId('preview').requestSubmit();
  }
}
