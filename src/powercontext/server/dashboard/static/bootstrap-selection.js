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
  function closeConfirm(details) {
    if (!details) return;
    details.open = false;
    const summary = details.querySelector('summary');
    if (summary && typeof summary.focus === 'function') summary.focus();
  }

  function setSubmitting(form, pending) {
    const submit = form && form.querySelector('[data-bootstrap-submit]');
    if (submit) submit.disabled = pending;
  }

  function stripStatusQuery() {
    if (!window.history || typeof window.history.replaceState !== 'function') return;
    try {
      const url = new URL(window.location.href);
      if (!url.searchParams.has('bootstrap_status')) return;
      url.searchParams.delete('bootstrap_status');
      window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    } catch {
      // Leave location unchanged if history API is restricted.
    }
  }

  document.addEventListener('click', event => {
    const cancel = event.target && event.target.closest ? event.target.closest('[data-bootstrap-cancel]') : null;
    if (!cancel) return;
    event.preventDefault();
    closeConfirm(cancel.closest('details[data-bootstrap-confirm]'));
  });

  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const active = document.activeElement;
    const details = active && active.closest ? active.closest('details[data-bootstrap-confirm][open]') : null;
    if (!details) return;
    event.preventDefault();
    closeConfirm(details);
  });

  document.addEventListener('htmx:beforeSend', event => {
    const elt = event.detail && event.detail.elt;
    const form = elt && elt.matches && elt.matches('form[data-bootstrap-form]')
      ? elt
      : (elt && elt.closest ? elt.closest('form[data-bootstrap-form]') : null);
    if (form) setSubmitting(form, true);
  });

  for (const name of ['htmx:afterRequest', 'htmx:sendError', 'htmx:responseError']) {
    document.addEventListener(name, event => {
      const elt = event.detail && event.detail.elt;
      const form = elt && elt.matches && elt.matches('form[data-bootstrap-form]')
        ? elt
        : (elt && elt.closest ? elt.closest('form[data-bootstrap-form]') : null);
      if (form) setSubmitting(form, false);
    });
  }

  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-bootstrap-form]').forEach(form => setSubmitting(form, false));
  });

  document.addEventListener('DOMContentLoaded', stripStatusQuery);
  document.addEventListener('htmx:afterSwap', stripStatusQuery);
})();
