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
import type { AgentDiscoveryReply, OpsComponents } from "../generated/ipc";
import { opsApi } from "../shared/ops";

const FOCUS_DELAY = 10_000;
const POLL_INTERVAL = 30_000;

// A missing report or an unreachable endpoint alone cannot establish a stop.
export function stoppedServiceEndpoint(components?: OpsComponents | null) {
  return components?.manager === "inactive" && components.liveness !== "live"
    ? components.endpoint
    : undefined;
}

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
// The service observation belongs only to the current Home refresh.
export function useAgentDiscovery(page: string, preview: boolean) {
  const [state, setState] = useState<Discovery>({
    reply: null,
    status: "checking",
  });
  const pending = useRef<{ manual: boolean } | null>(null);
  const lastRead = useRef(-Infinity);
  const homeInspection = useRef(0);
  const [homeStoppedEndpoint, setHomeStoppedEndpoint] = useState<string>();

  const inspectHome = useCallback(async () => {
    const request = ++homeInspection.current;
    setHomeStoppedEndpoint(undefined);
    const report = await opsApi.inspect().catch(() => null);
    if (homeInspection.current === request && report?.outcome === "succeeded")
      setHomeStoppedEndpoint(stoppedServiceEndpoint(report.components));
  }, []);

  const read = useCallback(
    async (manual: boolean) => {
      if (preview || (pending.current && (!manual || pending.current.manual)))
        return;
      const ticket = { manual };
      pending.current = ticket;
      lastRead.current = Date.now();
      if (page === "home") void inspectHome();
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
    [page, preview, inspectHome],
  );

  useEffect(() => {
    if (preview || (page !== "home" && page !== "connections")) return;
    // Discovery can be shared across navigation. Home still needs its own
    // inspection if the Services page already started the local read.
    if (page === "home" && pending.current) void inspectHome();
    void read(false);
    let deferredFocus: number | undefined;
    function refresh() {
      if (Date.now() - lastRead.current >= FOCUS_DELAY) void read(false);
    }
    function focus() {
      window.clearTimeout(deferredFocus);
      const remaining = FOCUS_DELAY - (Date.now() - lastRead.current);
      if (remaining > 0) deferredFocus = window.setTimeout(refresh, remaining);
      else refresh();
    }
    const timer = window.setInterval(refresh, POLL_INTERVAL);
    window.addEventListener("focus", focus);
    return () => {
      ++homeInspection.current;
      window.clearInterval(timer);
      window.clearTimeout(deferredFocus);
      window.removeEventListener("focus", focus);
    };
  }, [page, preview, read, inspectHome]);

  return { ...state, homeStoppedEndpoint, refresh: () => void read(true) };
}

export type AgentDiscovery = Discovery & { refresh: () => void };
