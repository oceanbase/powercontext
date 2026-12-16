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

import { useCallback, useEffect, useRef, useState } from "react";
import type { AgentDiscoveryReply } from "../generated/ipc";
import { opsApi } from "../shared/ops";

type Discovery = {
  reply: AgentDiscoveryReply | null;
  status: "checking" | "ready" | "failed" | "unavailable" | "unsupported";
};

function failureStatus(error: unknown): Discovery["status"] {
  switch (error) {
    case "unsupported_platform":
      return "unsupported";
    case "unavailable":
    case "integrity_failure":
      return "unavailable";
    default:
      return "failed";
  }
}

// Keep the last complete local read across navigation and service/account changes.
// No service records or account-specific evidence are cached here.
export function useAgentDiscovery(page: string, preview: boolean) {
  const [state, setState] = useState<Discovery>({
    reply: null,
    status: "checking",
  });
  const pending = useRef<{ manual: boolean } | null>(null);
  const lastRead = useRef(-Infinity);

  const read = useCallback(
    async (manual: boolean) => {
      if (preview || (pending.current && (!manual || pending.current.manual)))
        return;
      const ticket = { manual };
      pending.current = ticket;
      lastRead.current = Date.now();
      setState((previous) => ({ ...previous, status: "checking" }));
      try {
        const reply = await opsApi.agentDiscover({
          refreshHostVersions: manual,
        });
        if (pending.current === ticket) setState({ reply, status: "ready" });
      } catch (error) {
        if (pending.current === ticket)
          setState((previous) => ({
            ...previous,
            status: failureStatus(error),
          }));
      } finally {
        if (pending.current === ticket) pending.current = null;
      }
    },
    [preview],
  );

  useEffect(() => {
    if (preview || (page !== "home" && page !== "connections")) return;
    void read(false);
    function focus() {
      if (Date.now() - lastRead.current >= 10_000) void read(false);
    }
    window.addEventListener("focus", focus);
    return () => window.removeEventListener("focus", focus);
  }, [page, preview, read]);

  return { ...state, refresh: () => void read(true) };
}

export type AgentDiscovery = ReturnType<typeof useAgentDiscovery>;
