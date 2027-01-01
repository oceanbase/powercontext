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

document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!form.matches("[data-startup-form]")) return;
  event.preventDefault();
  const panel = form.closest("[data-startup-selection]");
  const confirm = form.querySelector("[type=submit]");
  if (confirm.disabled) return;
  confirm.disabled = true;
  let message = form.dataset.unknown;
  try {
    const response = await fetch(form.getAttribute("action"), {
      method: "POST",
      headers: { "If-Match": form.dataset.etag },
      body: new FormData(form),
    });
    const result = await response.json();
    if (!form.isConnected) return;
    if (response.ok && result.verified) {
      window.location.reload();
      return;
    }
    if (result.message) message = result.message;
  } catch {
    // 网络中断时服务端可能已经写入。仅提示重新读取。
  }
  panel.querySelector("details").hidden = true;
  const warning = panel.querySelector("[role=alert]");
  warning.querySelector("span").textContent = message;
  warning.hidden = false;
});
