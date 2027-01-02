/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */


// Dashboard 使用 HTMX 替换工作区。请求状态只属于发起预览的页面实例。
(() => {
  const current = new WeakMap();

  function clear(view) {
    current.get(view)?.abort();
    current.delete(view);
    view.querySelector("[type=submit]").disabled = false;
    const status = view.querySelector("[data-message]");
    status.textContent = status.dataset.hint;
    view.querySelector("[data-text]").textContent = "";
    view.querySelector("[data-copy-status]").textContent = "";
    view.querySelector("[data-size]").textContent = "";
    view.querySelector("[data-selected]").replaceChildren();
    view.querySelector("[data-omitted]").replaceChildren();
    view.querySelectorAll("[role=alert], [data-copy], [data-size], [data-text], [data-missing], [data-receipt]")
      .forEach(node => { node.hidden = true; });
  }

  function row(list, title, detail) {
    const item = document.createElement("li");
    item.className = "mb-2";
    item.textContent = title;
    if (detail) {
      const source = document.createElement("div");
      source.className = "text-secondary font-monospace small";
      source.textContent = detail;
      item.append(source);
    }
    list.append(item);
  }

  function render(view, result, budget) {
    const text = result.content ?? "";
    const receipt = result.receipt;
    const bytes = new TextEncoder().encode(text).byteLength;
    const size = view.querySelector("[data-size]");
    size.textContent = `${bytes} / ${budget} B · UTF-8`;
    size.hidden = false;
    const status = view.querySelector("[data-message]");
    status.textContent = "";
    if (text) {
      const original = view.querySelector("[data-text]");
      original.textContent = text;
      original.hidden = false;
      view.querySelector("[data-copy]").hidden = false;
    } else {
      const limited = receipt?.omitted.some(item =>
        ["below_min_bytes", "no_fitting_truncation"].includes(item.reason));
      status.textContent = limited ? status.dataset.budget :
        receipt?.no_matches ? status.dataset.noMatches : status.dataset.empty;
    }
    if (!receipt) {
      view.querySelector("[data-missing]").hidden = false;
      return;
    }
    const selected = view.querySelector("[data-selected]");
    if (!receipt.selected.length) row(selected, selected.dataset.empty);
    for (const item of receipt.selected) {
      const state = item.truncated ? selected.dataset.short : selected.dataset.full;
      row(selected, `${item.kind} · ${selected.dataset.revision} ${item.revision} · ${state} · ${item.bytes} B`,
        `${item.scope} / ${item.artifact}`);
    }
    const omitted = view.querySelector("[data-omitted]");
    if (!receipt.omitted.length) row(omitted, omitted.dataset.empty);
    for (const item of receipt.omitted) {
      const label = omitted.dataset[item.reason];
      row(omitted, `${item.family} · ${label || item.reason} × ${item.count}`, label ? item.reason : "");
    }
    view.querySelector("[data-receipt]").hidden = false;
  }

  document.addEventListener("input", event => {
    const view = event.target.closest("[data-preview]");
    if (view) clear(view);
  });

  document.addEventListener("change", event => {
    if (event.target.id !== "scope") return;
    const view = document.querySelector("[data-preview]");
    if (!view) return;
    view.querySelector("form").reset();
    clear(view);
  }, true);

  document.addEventListener("submit", async event => {
    const form = event.target;
    if (!form.matches("[data-preview-form]")) return;
    event.preventDefault();
    const view = form.closest("[data-preview]");
    const submit = form.querySelector("[type=submit]");
    if (submit.disabled || document.getElementById("scope").value !== form.dataset.scope) return;
    clear(view);
    const values = new FormData(form);
    const query = values.get("query");
    const families = values.getAll("families");
    const budget = form.elements.max_bytes;
    form.querySelector("#preview-required").hidden = Boolean(query.trim());
    form.querySelector("#preview-families").hidden = families.length > 0;
    form.querySelector("#preview-limit").hidden = families.length <= Number(form.dataset.limit);
    form.querySelector("#preview-valid").hidden = budget.validity.valid;
    if (form.querySelector("[role=alert]:not([hidden])")) return;

    const request = new AbortController();
    current.set(view, request);
    const status = view.querySelector("[data-message]");
    status.textContent = status.dataset.loading;
    submit.disabled = true;
    const max_bytes = budget.valueAsNumber;
    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope_id: form.dataset.scope, query, families, max_bytes }),
        signal: request.signal,
      });
      if (!response.ok) {
        if (!request.signal.aborted) {
          status.textContent = [401, 403].includes(response.status) ? status.dataset.denied : status.dataset.failed;
        }
        return;
      }
      const result = await response.json();
      if (view.isConnected && !request.signal.aborted) render(view, result, max_bytes);
    } catch {
      if (!request.signal.aborted) status.textContent = status.dataset.failed;
    } finally {
      if (!request.signal.aborted) submit.disabled = false;
    }
  });

  document.addEventListener("click", async event => {
    if (!event.target.matches("[data-preview] [data-copy]")) return;
    const view = event.target.closest("[data-preview]");
    const request = current.get(view);
    if (!request) return;
    const status = view.querySelector("[data-copy-status]");
    try {
      await navigator.clipboard.writeText(view.querySelector("[data-text]").textContent);
      if (!request.signal.aborted) status.textContent = status.dataset.done;
    } catch {
      if (!request.signal.aborted) status.textContent = status.dataset.failed;
    }
  });
})();
