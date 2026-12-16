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

import { useEffect, useRef, useState } from "react";
import type {
  AccessPrincipal,
  AgentHostStatus,
  DesktopState,
} from "../generated/ipc";

type Owner = {
  serviceId: string;
  principal: Pick<AccessPrincipal, "type" | "id">;
};
type Binding = Owner & {
  hostId: string;
  installationId: string;
  bindingGeneration: number;
};
export type AgentUsageRecord = Binding & {
  label: string;
  latest: { operation: "saved" | "found"; occurredAt: number } | null;
};

type Page = { records: readonly AgentUsageRecord[]; next: string | null };

// An authenticated adapter must supply only current verified bindings and
// successful saves or nonempty lookups. No such capability exists in OpenAPI
// today. This is a local projection, never an HTTP request or response type.
export type VerifiedUsageSource = Owner & {
  generation: number;
  profileId: string;
  endpoint: string;
  bindings: readonly (Binding & { instanceRef: string })[];
  readPage: (
    cursor: string | null,
  ) => Promise<Page | "denied" | "invalid_cursor" | "unavailable">;
};

function sameOwner(a: Owner, b: Owner) {
  return (
    a.serviceId === b.serviceId &&
    a.principal.type === b.principal.type &&
    a.principal.id === b.principal.id
  );
}

function activeSource(
  state: DesktopState | null,
  source?: VerifiedUsageSource,
) {
  const active = state?.active;
  const identity = active?.report.connectionIdentity?.value;
  if (
    !source ||
    source.generation !== state?.generation ||
    source.generation !== active?.generation ||
    source.profileId !== active.connectionId ||
    source.endpoint !==
      state.profiles.find((p) => p.id === active.connectionId)?.endpoint ||
    !active.report.compatibilityVerified ||
    active.report.connectionIdentity?.error ||
    identity?.authentication !== "authenticated" ||
    !identity.principal ||
    !sameOwner(source, {
      serviceId: identity.server_id,
      principal: identity.principal,
    })
  )
    return;
  return source;
}

type Results = {
  source: VerifiedUsageSource;
  records: AgentUsageRecord[];
  next: string | null;
  status: "loading" | "ready" | "failed";
};

export function useAgentUsage(
  state: DesktopState | null,
  capability?: VerifiedUsageSource,
) {
  const source = activeSource(state, capability);
  const [result, setResult] = useState<Results>();
  const ticket = useRef(0);
  // Adapters replace the immutable source on account, service or binding
  // changes. Hide old results immediately, before the next effect runs.
  const current = result?.source === source ? result : undefined;
  async function load(
    from?: Results,
    previous?: Results,
    restart = true,
  ): Promise<void> {
    if (!source) return;
    const id = ++ticket.current;
    const records = from?.records ?? [];
    const next = from?.next ?? null;
    const retained = previous ?? { source, records, next };
    setResult({ ...retained, status: "loading" });
    const page = await source
      .readPage(next)
      .catch(() => "unavailable" as const);
    if (id !== ticket.current) return;
    if (page === "unavailable") {
      setResult({ ...retained, status: "failed" });
      return;
    }
    const clear = () =>
      setResult({ source, records: [], next: null, status: "failed" });
    if (page === "denied") return clear();
    // One active generation per installation. Never arbitrate a conflicting
    // pair by timestamp or combine pages from different binding sets.
    const ids = new Set(records.map((r) => r.installationId));
    const visible: AgentUsageRecord[] = [];
    if (
      page !== "invalid_cursor" &&
      page.records.length <= 50 &&
      (!page.next || page.next !== next)
    ) {
      for (const record of page.records) {
        if (!sameOwner(record, source)) continue;
        if (
          !record.installationId ||
          ids.has(record.installationId) ||
          !Number.isSafeInteger(record.bindingGeneration) ||
          (record.latest &&
            (!["saved", "found"].includes(record.latest.operation) ||
              !Number.isFinite(new Date(record.latest.occurredAt).getTime())))
        ) {
          if (restart) return load(undefined, undefined, false);
          return clear();
        }
        ids.add(record.installationId);
        visible.push(record);
      }
      setResult({
        source,
        records: [...records, ...visible],
        next: page.next,
        status: "ready",
      });
    } else if (restart && next) {
      return load(undefined, undefined, false);
    } else clear();
  }
  useEffect(() => {
    setResult(undefined);
    void load();
    return () => {
      ++ticket.current;
    };
  }, [source]);

  function match(host: AgentHostStatus) {
    if (
      !source ||
      !host.instanceRef ||
      host.endpointMatchKind !== "exact" ||
      host.serviceRelation !== "active_service" ||
      host.matchedProfileIds.length !== 1 ||
      host.configuredEndpoint !== source.endpoint.replace(/\/+$/, "") ||
      !state?.active ||
      !host.matchedProfileIds.includes(state.active.connectionId)
    )
      return;
    const bindings = source.bindings.filter(
      (b) =>
        b.hostId === host.hostId &&
        b.instanceRef === host.instanceRef &&
        sameOwner(b, source),
    );
    if (bindings.length !== 1) return;
    const binding = bindings[0];
    if (
      source.bindings.filter((b) => b.installationId === binding.installationId)
        .length !== 1
    )
      return;
    return current?.records.find(
      (record) =>
        record.hostId === binding.hostId &&
        record.installationId === binding.installationId &&
        record.bindingGeneration === binding.bindingGeneration,
    );
  }

  return {
    match,
    records: current?.records ?? [],
    status: current?.status,
    refresh: () => void load(undefined, current),
    more:
      current?.next && current.status !== "loading"
        ? () => void load(current)
        : undefined,
  };
}
