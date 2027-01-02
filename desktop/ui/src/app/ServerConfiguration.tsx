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

import { invoke } from "@tauri-apps/api/core";
import { useState } from "react";
import type {
  ServerConfigurationResponse,
  ServerConfigurationChange,
  UpdateConfigResponse,
} from "../generated/ipc";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";

type Status =
  | "loading"
  | "saving"
  | "saved"
  | "invalid"
  | "unavailable"
  | "failed";

export function ServerConfiguration({
  generation,
  endpoint,
  zh,
}: {
  generation: number;
  endpoint?: string;
  zh: boolean;
}) {
  const [data, setData] = useState<ServerConfigurationResponse>();
  const [filter, setFilter] = useState("");
  const [draft, setDraft] = useState<Record<number, string>>({});
  const [status, setStatus] = useState<Status>();
  const local =
    !endpoint ||
    /^(?:https?:\/\/)(?:localhost|127(?:\.\d+){3}|\[::1\])(?::|\/|$)/i.test(
      endpoint,
    );
  const busy = status === "loading" || status === "saving";
  const dirty = Object.keys(draft).length > 0;
  const labels = {
    loading: zh ? "正在读取…" : "Loading…",
    saving: zh ? "正在保存…" : "Saving…",
    invalid: zh
      ? "请检查修改值的 JSON 格式。"
      : "Check the JSON syntax of your changes.",
    unavailable: zh
      ? "无法读取配置，请检查服务版本和访问权限。"
      : "Check the Server version and your access.",
    failed: zh
      ? "未能确认保存结果。请重新读取后再修改。"
      : "Save unconfirmed. Reload before editing again.",
    saved: zh
      ? "配置已保存。重启相关进程后静态配置生效。"
      : "Saved. Restart affected processes to apply static settings.",
  };

  async function load() {
    setStatus("loading");
    try {
      setData(
        await invoke<ServerConfigurationResponse>("read_server_configuration", {
          generation,
        }),
      );
      setDraft({});
      setStatus(undefined);
    } catch {
      setData(undefined);
      setStatus("unavailable");
    }
  }

  async function save() {
    if (!data || busy || !dirty) return;
    const items: ServerConfigurationChange[] = [];
    try {
      for (const [index, text] of Object.entries(draft)) {
        const { name, level, config_id } = data.items[Number(index)];
        items.push({ name, level, config_id, value: JSON.parse(text) });
      }
    } catch {
      setStatus("invalid");
      return;
    }
    setStatus("saving");
    try {
      const result = await invoke<UpdateConfigResponse>(
        "update_server_configuration",
        { generation, request: { items } },
      );
      setData({
        ...data,
        items: data.items.map((item) => {
          const saved = result.items.find(
            (x) => x.name === item.name && x.config_id === item.config_id,
          );
          return saved ? { ...item, value: saved.value } : item;
        }),
      });
      setDraft({});
      setStatus("saved");
    } catch {
      setStatus("failed");
    }
  }

  return (
    <section
      className="settings-section"
      aria-labelledby="server-configuration"
    >
      <h3 id="server-configuration">
        {zh ? "当前服务配置" : "Connected Server"}
      </h3>
      <div className="settings-list settings-panel">
        <div className="settings-control-row">
          <span>
            <strong>{zh ? "运行参数" : "Runtime settings"}</strong>
            <small>
              {endpoint}
              {local
                ? zh
                  ? " · 通过本机模型设置更换地址和凭据。"
                  : " · Use local model settings for endpoints and credentials."
                : zh
                  ? " · 修改模型地址前，请确认该地址可以接收已部署的凭据。"
                  : " · Only use endpoints trusted to receive deployed credentials."}
            </small>
          </span>
          <Button
            variant="outline"
            disabled={
              busy || (data !== undefined && dirty && status !== "failed")
            }
            onClick={() => void load()}
          >
            {zh ? "读取配置" : "Load settings"}
          </Button>
        </div>
        {data && (
          <>
            <div className="settings-control-row">
              <Input
                value={filter}
                aria-label={zh ? "筛选参数" : "Filter settings"}
                placeholder={
                  zh ? "参数名或配置 ID" : "Parameter or configuration ID"
                }
                onChange={(e) => setFilter(e.target.value)}
              />
              <Button
                disabled={!dirty || busy || status === "failed"}
                onClick={() => void save()}
              >
                {zh ? "保存" : "Save"} ({Object.keys(draft).length})
              </Button>
            </div>
            {data.items.map((item, i) => {
              const label = [item.config_id ?? item.level, item.name]
                .filter(Boolean)
                .join(" · ");
              if (!label.toLowerCase().includes(filter.trim().toLowerCase()))
                return null;
              const value = JSON.stringify(item.value);
              const readOnly =
                item.edit_level === "readonly" ||
                (local && item.name.endsWith("_base_url"));
              return (
                <div key={label} className="settings-control-row">
                  <span>
                    <strong>{item.name}</strong>
                    <small>
                      {item.config_id ?? item.level} · {item.edit_level}
                    </small>
                  </span>
                  <Input
                    aria-label={label}
                    value={draft[i] ?? value}
                    readOnly={readOnly}
                    disabled={busy || status === "failed"}
                    onChange={(event) => {
                      const next = { ...draft };
                      if (event.target.value === value) delete next[i];
                      else next[i] = event.target.value;
                      setDraft(next);
                      setStatus(undefined);
                    }}
                  />
                </div>
              );
            })}
          </>
        )}
        {status && <p role="status">{labels[status]}</p>}
      </div>
    </section>
  );
}
