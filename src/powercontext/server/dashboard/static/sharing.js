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

const el = id => document.getElementById(id);
const t = JSON.parse(el('sharing-labels').textContent);
const dialog = el('editor');
const confirmAction = el('confirm-action');
const titles = new Map();
let org, base, destination, picker, change, reading, selecting;

function node(tag, classes, ...content) {
  const item = document.createElement(tag);
  item.className = classes;
  item.append(...content);
  return item;
}

function button(label, action, classes = 'btn btn-sm') {
  const item = node('button', classes, label);
  item.type = 'button';
  item.addEventListener('click', action);
  return item;
}

function notice(message, error = false) {
  const box = el('notice');
  box.hidden = !message;
  box.className = error ? 'alert alert-danger' : 'alert alert-success';
  box.replaceChildren(message);
  if (error) box.append(button(t.reload, () => location.reload(), 'btn btn-sm ms-3'));
}

async function request(url, method = 'GET', body, signal) {
  const headers = method === 'GET' ? {} : {
    'Content-Type': 'application/json', 'X-CSRF-Token': el('sharing').dataset.csrf,
  };
  const response = await fetch(url, {method, headers, body: JSON.stringify(body), signal, cache: 'no-store'});
  if (response.status === 401) location.replace('/dashboard/login');
  if (!response.ok) {
    const error = new Error();
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

function label(row) {
  const kind = row.owner_kind || 'standalone';
  if (kind === 'personal') return t.personal;
  return t[kind] + ' · ' + row.title;
}

function remember(row) {
  row.display_title = label(row);
  titles.set(row.scope_id, row);
  if (row.owner_id) titles.set(row.owner_id, row);
}

function selectScope(id, mode, multiple = false) {
  const field = el(id);
  const endpoint = '/dashboard/sharing/options?' + new URLSearchParams({mode, slug: org.org_slug});
  if (id !== 'target') selecting = new AbortController();
  const options = scopePickerOptions(field, selecting?.signal, '', result => result.items.forEach(remember), endpoint);
  return new TomSelect(field, {
    ...options, preload: 'focus', maxItems: multiple ? 100 : 1,
    plugins: multiple ? ['remove_button', 'virtual_scroll'] : ['virtual_scroll'],
    closeAfterSelect: true,
  });
}

function title(id) {
  return titles.get(id)?.display_title || t.unavailable + ' · ' + id;
}

function provider(id) {
  return id === org.id ? t.you : t.member + ' · ' + id;
}

function tag(state) {
  const color = ['manual', 'automatic'].includes(state) ? 'green' : state === 'pending' ? 'blue' : 'secondary';
  return node('span', 'badge bg-' + color + '-lt', t[state]);
}

function row(...content) {
  return node('div', 'd-flex flex-wrap align-items-center gap-2 border-top py-3', ...content);
}

function openDialog(heading, subject, action, submit, section = '', hint = '', destructive = false) {
  el('change').reset();
  for (const id of ['entry-fields', 'grant-fields', 'rule-fields']) {
    el(id).disabled = el(id).hidden = id !== section;
  }
  el('editor-title').textContent = heading;
  el('subject').textContent = subject;
  el('subject').hidden = !subject;
  el('consequence').textContent = hint;
  el('consequence').hidden = !hint;
  el('modal-error').textContent = '';
  dialog.querySelector('[data-scope-error]').hidden = true;
  confirmAction.className = destructive ? 'btn btn-danger' : 'btn btn-primary';
  confirmAction.textContent = action;
  confirmAction.disabled = false;
  change = submit;
  dialog.showModal();
}

function confirmChange(heading, subject, hint, submit, destructive = true) {
  openDialog(heading, subject, heading, submit, '', hint, destructive);
  (destructive ? el('cancel') : confirmAction).focus();
}

function edit(share) {
  const key = crypto.randomUUID();
  const existing = share?.entries.map(entry => entry.source_scope_id) || [];
  const grants = share?.grants || [];
  el('name').readOnly = !!share;
  openDialog(share ? t.edit : t.new, '', share ? t.save : t.create, () => {
    const entries = picker.items.map(source_scope_id => ({source_scope_id, family: 'experience'}));
    if (!share) return request(base + '/shares', 'POST', {name: el('name').value.trim(), request_id: key, entries});
    return request(base + '/shares/' + share.share_id + '/entries', 'PUT', {
      entries, expected_version: share.version,
      confirmed_grant_ids: el('expand').checked ? grants.map(g => g.grant_id) : [],
    });
  }, 'entry-fields');
  el('name').value = share?.name || '';
  el('affected').replaceChildren(...grants.map(g => node('li', '', title(g.recipient.id))));
  picker = selectScope('sources', 'source', true);
  for (const id of existing) {
    picker.addOption({scope_id: id, display_title: title(id)});
    picker.addItem(id, true);
  }
  const check = () => {
    const expanded = grants.length && picker.items.some(id => !existing.includes(id));
    el('expansion').hidden = !expanded;
    el('expand').checked = false;
    el('expand').required = !!expanded;
    const empty = !picker.items.length;
    el('consequence').textContent = t.pause_hint;
    el('consequence').hidden = !share || !empty;
    confirmAction.disabled = (!share && empty) || !el('name').value.trim();
  };
  picker.on('change', check);
  el('name').oninput = check;
  check();
  if (share) picker.focus();
  else el('name').focus();
}

function grant(share) {
  const summary = share.name + ' · ' + share.entries.map(e => title(e.source_scope_id)).join(' / ');
  openDialog(t.add, summary, t.grant, () => {
    const selected = picker.options[picker.getValue()];
    return request(base + '/shares/' + share.share_id + '/grants', 'POST', {
      recipient: {kind: selected.owner_kind, id: selected.owner_id}, expected_version: share.version,
      families: ['experience'], retain: true, derive_skill: true,
    });
  }, 'grant-fields');
  picker = selectScope('recipient', 'recipient');
  confirmAction.disabled = true;
  picker.on('change', value => {
    const duplicate = value && share.grants.some(g => g.recipient.id === picker.options[value].owner_id);
    el('modal-error').textContent = duplicate ? t.already : '';
    confirmAction.disabled = !value || duplicate;
  });
  picker.focus();
}

function shareCard(share) {
  const actions = node('div', 'd-flex flex-wrap gap-2 align-items-center',
    node('h2', 'mb-0 me-auto text-break', share.name),
    button(t.edit, () => edit(share)), button(t.add, () => grant(share), 'btn btn-sm btn-outline-primary'));
  const sources = share.entries.map(entry => title(entry.source_scope_id));
  const body = node('div', 'card-body pb-0', actions, node('p', 'mt-2 mb-3 text-secondary', sources.join(' / ') || t.paused));
  if (!share.grants.length) body.append(row(t.none));
  for (const item of share.grants) {
    const name = title(item.recipient.id);
    const revoke = () => confirmChange(t.revoke, share.name + ' → ' + name, t.retain, () =>
      request(base + '/share-grants/' + item.grant_id + '/revoke', 'POST', {expected_version: item.version}));
    body.append(row(node('strong', 'me-auto', name), tag(item.subscription), button(t.revoke, revoke)));
  }
  return node('article', 'card', body);
}

async function outgoing(signal) {
  const {items} = await request(base + '/shares', 'GET', undefined, signal);
  if (signal.aborted) return;
  titles.clear();
  const sources = items.flatMap(s => s.entries.map(e => e.source_scope_id));
  const recipients = items.flatMap(s => s.grants.map(g => g.recipient.id));
  for (const [mode, keys] of [['source', sources], ['recipient', recipients]]) {
    const ids = [...new Set(keys)];
    for (let i = 0; i < ids.length; i += 25) {
      const params = new URLSearchParams({mode, slug: org.org_slug});
      for (const id of ids.slice(i, i + 25)) params.append('selected', id);
      const result = await request('/dashboard/sharing/options?' + params, 'GET', undefined, signal);
      result.items.forEach(remember);
    }
  }
  if (signal.aborted) return;
  el('outgoing').replaceChildren(...items.map(shareCard));
  if (!items.length) el('outgoing').append(node('div', 'card card-body text-center py-5',
    node('h2', '', t.empty), node('p', 'text-secondary mb-0', t.start)));
}

function setRule(target, provider_id, rule, enabled) {
  return request(base + '/auto-subscriptions', 'PUT', {
    recipient: {kind: target.owner_kind, id: target.owner_id}, provider_id,
    enabled, expected_version: rule?.version || 0, family: 'experience',
  });
}

function newRule(target, rules) {
  const input = el('provider');
  openDialog(t.add_rule, label(target), t.enable,
    () => setRule(target, input.value.trim(), rules.get(input.value.trim()), true),
    'rule-fields', t.rule_help);
  input.oninput = () => {
    const id = input.value.trim();
    const duplicate = rules.get(id)?.enabled;
    confirmAction.disabled = !id || !!duplicate;
    el('modal-error').textContent = duplicate ? t.already_enabled : '';
  };
  confirmAction.disabled = true;
  input.focus();
}

function ruleButton(target, provider_id, rule) {
  const enabled = !rule?.enabled;
  const action = enabled ? t.enable : t.disable;
  const subject = provider(provider_id) + ' → ' + label(target);
  return button(action, () => confirmChange(action, subject, enabled ? t.rule_help : t.disable_hint,
    () => setRule(target, provider_id, rule, enabled), !enabled));
}

function invitation(target, item) {
  const enabled = !['manual', 'automatic'].includes(item.subscription);
  const changeSubscription = () => request(base + '/share-grants/' + item.grant_id + '/subscription', 'PUT',
    {enabled, families: ['experience'], expected_version: item.version});
  const summary = node('div', 'me-auto', node('strong', '', item.share_name),
    node('div', 'text-secondary small', t.from + ' · ' + provider(item.provider_id)));
  const entry = row(summary, tag(item.subscription));
  if (item.subscription !== 'expired') {
    entry.append(button(enabled ? t.subscribe : t.stop, () => {
      if (enabled) save(changeSubscription);
      else confirmChange(t.stop, item.share_name + ' → ' + label(target), t.retain, changeSubscription);
    }));
  }
  return entry;
}

async function inbox(signal) {
  const target = destination.options[destination.getValue()];
  if (!target) return;
  const data = await request(base + '/share-inbox/' + target.owner_kind + '/' + target.owner_id, 'GET', undefined, signal);
  if (signal.aborted) return;
  const list = node('section', 'card card-body pb-0 mt-3', node('p', 'text-secondary', t.target_help));
  const path = '/dashboard/methods?scope=' + encodeURIComponent(target.scope_id);
  const view = node('a', 'btn btn-sm', t.view);
  view.href = path + '&kind=experience';
  const dream = node('a', 'btn btn-sm', t.dream);
  dream.href = path + '&kind=skill&generate=1&generation_mode=dream&evidence_type=experience';
  if (target.readable) list.append(node('div', 'd-flex flex-wrap gap-2 mb-3', view, dream));
  for (const item of data.grants) list.append(invitation(target, item));
  if (!data.grants.length) list.append(row(t.no_invites));
  const byProvider = new Map(data.rules.map(rule => [rule.provider_id, rule]));
  const heading = node('div', 'd-flex align-items-center flex-wrap gap-2 mb-2',
    node('h2', 'mb-0 me-auto', t.rules), button(t.add_rule, () => newRule(target, byProvider)));
  const rules = node('section', 'card card-body pb-0 mt-3', heading, node('p', 'text-secondary', t.rule_help));
  const providers = new Set([...data.grants, ...data.rules].map(item => item.provider_id));
  for (const id of providers) {
    rules.append(row(node('span', 'me-auto', provider(id)), ruleButton(target, id, byProvider.get(id))));
  }
  el('inbox').replaceChildren(list, rules);
}

async function refresh(saved = false) {
  reading?.abort();
  reading = new AbortController();
  const {signal} = reading;
  const sent = !el('sent').hidden;
  const list = el(sent ? 'outgoing' : 'inbox');
  list.replaceChildren();
  list.setAttribute('aria-busy', 'true');
  notice('');
  try {
    if (sent) await outgoing(signal);
    else await inbox(signal);
    if (!signal.aborted && saved) notice(t.saved);
  } catch (error) {
    if (!signal.aborted) notice(error.status === 403 ? t.denied : t.error, true);
  } finally {
    if (!signal.aborted) list.removeAttribute('aria-busy');
  }
}

async function save(submit) {
  if (el('sharing').inert) return;
  el('sharing').inert = true;
  confirmAction.disabled = true;
  try {
    await submit();
    if (dialog.open) dialog.close();
    await refresh(true);
  } catch (error) {
    const message = error.status === 409 ? t.conflict : error.status === 403 ? t.denied : t.unknown;
    if (dialog.open) dialog.close();
    el('workspace').hidden = true;
    el('outgoing').replaceChildren();
    el('inbox').replaceChildren();
    notice(message, true);
  } finally {
    el('sharing').inert = false;
  }
}

function switchTab(sent) {
  el('sent').hidden = !sent;
  el('received').hidden = sent;
  for (const id of ['mine', 'subscriptions']) {
    const selected = (id === 'mine') === sent;
    el(id).classList.toggle('active', selected);
    el(id).setAttribute('aria-pressed', selected);
  }
  refresh();
}

async function start() {
  const memberships = await request('/v1/my/orgs');
  org = memberships.find(member => member.state === 'active');
  if (!org) return notice(t.no_org);
  base = '/v1/orgs/' + encodeURIComponent(org.org_slug);
  el('organization').textContent = org.org_name;
  el('my-id').textContent = org.id;
  el('workspace').hidden = false;
  el('mine').onclick = () => switchTab(true);
  el('subscriptions').onclick = () => switchTab(false);
  el('new').onclick = () => edit(null);
  el('cancel').onclick = () => dialog.close();
  dialog.oncancel = event => { if (el('sharing').inert) event.preventDefault(); };
  dialog.onclose = () => {
    selecting?.abort();
    picker?.destroy();
    picker = null;
    change = null;
  };
  el('change').onsubmit = event => {
    event.preventDefault();
    save(change);
  };
  destination = selectScope('target', 'target');
  destination.on('change', () => refresh());
  await refresh();
}

window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
start().catch(() => notice(t.error, true));
