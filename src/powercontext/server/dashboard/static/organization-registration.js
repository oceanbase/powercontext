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
  const panel = document.getElementById("registration");
  if (!window.crypto?.subtle) return;
  const form = panel.querySelector("form");
  const token = document.getElementById("registration-token");
  const saved = document.getElementById("registration-saved");
  const submit = form.querySelector('button[type="submit"]');
  const reveal = document.getElementById("registration-reveal");
  const error = form.querySelector('[role="alert"]');
  const hex = bytes => Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");

  const requirements = document.getElementById("registration-requirements");
  const issueToken = () => { if (!token.value) token.value = hex(crypto.getRandomValues(new Uint8Array(32))); };
  async function previewInvitation() {
    const code = location.hash.slice(1);
    const problem = document.getElementById("join-problem");
    const showProblem = (message) => {
      problem.querySelector("p").textContent = message;
      requirements.hidden = true;
      problem.hidden = false;
    };
    if (!code) {
      showProblem(form.dataset.invalid);
      return;
    }
    requirements.textContent = requirements.dataset.checking;
    try {
      const response = await fetch("/dashboard/join", {
        method: "POST", body: new URLSearchParams({code}), redirect: "error",
      });
      if (!response.ok) {
        showProblem(response.status >= 500 ? requirements.dataset.unavailable : form.dataset.invalid);
        if (response.status === 403) {
          const recovery = document.getElementById("join-recovery");
          recovery.hidden = false;
          recovery.addEventListener("click", () => {
            document.getElementById("registration-code").value = code;
            problem.hidden = true;
            form.hidden = false;
            token.focus();
          });
        }
        return;
      }
      const invitation = await response.json();
      const title = document.getElementById("join-title");
      title.textContent = title.dataset.title.replace("{organization}", () => invitation.org_name);
      document.getElementById("join-email").textContent = invitation.email;
      const role = document.getElementById("join-role");
      role.textContent = role.dataset[invitation.member_kind];
      document.getElementById("join-invitation").hidden = false;
      document.getElementById("registration-code").value = code;
      issueToken();
      requirements.hidden = true;
      form.hidden = false;
    } catch {
      showProblem(requirements.dataset.unavailable);
    }
  }

  if (panel.hasAttribute("data-join")) {
    for (const link of document.querySelectorAll(".display-preferences a")) link.hash = location.hash;
    window.addEventListener("hashchange", () => location.reload());
    previewInvitation();
  } else {
    requirements.hidden = true;
    form.hidden = false;
    panel.addEventListener("toggle", () => { if (panel.open) issueToken(); });
  }
  reveal.addEventListener("click", () => {
    const show = token.type === "password";
    token.type = show ? "text" : "password";
    reveal.textContent = show ? form.dataset.hide : form.dataset.show;
    reveal.setAttribute("aria-pressed", String(show));
    if (show) token.select();
  });
  saved.addEventListener("change", () => { submit.disabled = !saved.checked; });
  token.addEventListener("input", () => {
    saved.checked = false;
    submit.disabled = true;
  });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (form.inert) return;
    form.inert = true;
    error.hidden = true;
    try {
      const candidate = token.value;
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(candidate));
      const name = document.getElementById("registration-name").value.trim();
      const payload = {
        invitation_code: document.getElementById("registration-code").value.trim(),
        token_digest: hex(new Uint8Array(digest)),
      };
      if (name) payload.name = name;
      const response = await fetch("/v1/org-registration", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload),
        redirect: "error",
      });
      if (response.status === 200) {
        const login = document.getElementById("token");
        login.value = candidate;
        const next = login.form.elements.namedItem("next");
        if (next) next.value = "/dashboard/home";
        login.form.requestSubmit();
        return;
      }
      if ([400, 403, 422].includes(response.status)) error.textContent = form.dataset.invalid;
      else if (response.status === 409) error.textContent = form.dataset.conflict;
      else error.textContent = form.dataset.retry;
    } catch {
      error.textContent = form.dataset.retry;
    } finally {
      form.inert = false;
    }
    error.hidden = false;
  });
})();
