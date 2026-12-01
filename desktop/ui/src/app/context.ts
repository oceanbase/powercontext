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

import type { CheckReport, DesktopState } from "../generated/ipc";
import type { operations } from "../generated/operations";
import { desktopApi } from "../shared/ipc";

export async function refreshConnectionState(
  onState: (state: DesktopState) => void,
) {
  const next = await desktopApi.state().catch(() => null);
  if (next) onState(next);
}

// Compare the common canonical address spellings without rewriting what native receives.
export function connectionEndpointKey(input: string): string {
  const address = input.trim().replace(/\/+$/, "");
  const parts =
    /^(https?:\/\/(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])(?::[0-9]+)?)(\/.*)?$/i.exec(
      address,
    );
  if (!parts) return address;
  try {
    return new URL(parts[1]).origin + (parts[2] ?? "");
  } catch {
    return address;
  }
}

export function operationSupported(
  report: CheckReport | undefined,
  operation: keyof typeof operations,
): boolean {
  return (
    !!report?.compatibilityVerified &&
    report.supportedOperations.includes(operation)
  );
}

export function connectionPrincipal(report: CheckReport | undefined) {
  return report?.connectionIdentity
    ? report.connectionIdentity.value?.principal
    : report?.compatibilityVerified
      ? report.identity.value?.principal
      : undefined;
}

export function connectionAccessMode(report: CheckReport | undefined) {
  if (report?.connectionIdentity) {
    return {
      value: report.connectionIdentity.value?.access_mode ?? null,
      error: report.connectionIdentity.error,
    };
  }
  if (!report?.compatibilityVerified) return undefined;
  return {
    value: report.identity.value?.mode ?? null,
    error: report.identity.error,
  };
}

export function identityVerified(report: CheckReport | undefined): boolean {
  return report?.connectionIdentity
    ? !!report.connectionIdentity.value
    : !!report?.compatibilityVerified && !!report.identity.value;
}

export function connectionVerified(report: CheckReport | undefined): boolean {
  return (
    report?.liveness.value?.status === "ok" &&
    !report.liveness.error &&
    report.compatibilityVerified &&
    identityVerified(report)
  );
}

// Presentation only: operation authorization remains at the native boundary.
export function activeCheckReport(state: DesktopState | null) {
  const active = state?.active;
  if (!active) return undefined;
  return connectionCheckReport(state, active.connectionId);
}

export function connectionCheckReport(
  state: DesktopState | null,
  connectionId: string,
) {
  if (!state) return undefined;
  const profile = state?.profiles.find((item) => item.id === connectionId);
  if (!profile) {
    return state.active?.connectionId === connectionId
      ? state.active.report
      : undefined;
  }
  const reports = state.reports.filter(
    (item) =>
      item.connectionId === connectionId && item.revision === profile.revision,
  );
  if (
    state.active?.connectionId === connectionId &&
    state.active.report.revision === profile.revision
  ) {
    reports.push(state.active.report);
  }
  return reports.reduce<(typeof reports)[number] | undefined>(
    (latest, report) =>
      !latest || report.checkedAt > latest.checkedAt ? report : latest,
    undefined,
  );
}
