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

import type {
  AccessPrincipal,
  ApiFailure,
  CheckReport,
  DesktopState,
  ProfileView,
} from "../generated/ipc";
import type { operations } from "../generated/operations";
import { desktopApi } from "../shared/ipc";

export const STARTUP_CONTEXT_KEY = "desktop-last-context-v1";
export const LEGACY_STARTUP_KEYS = [
  "active-connection-id",
  "active-scope-id",
] as const;

export type SavedStartupContext = {
  version: 1;
  connectionId: string;
  profileRevision: number;
  endpoint: string;
  serverId: string;
  authentication: "disabled" | "authenticated";
  accessMode: "disabled" | "enforced";
  principal: Pick<AccessPrincipal, "type" | "id"> | null;
  scopeId: string;
};

export type StartupCheckOutcome =
  | "matched"
  | "unreachable"
  | "identity_changed"
  | "unverifiable";

const RETRYABLE_STARTUP_ERRORS = new Set([
  "network",
  "timeout",
  "server",
  "busy",
  "authentication_unavailable",
  "runtime_not_ready",
]);

const NON_RETRYABLE_STARTUP_ERRORS = new Set([
  "unauthorized",
  "forbidden",
  "invalid_credential",
  "credential_missing",
  "credential_unavailable",
  "tls",
  "invalid_certificate",
  "redirect",
  "insecure_transport",
  "invalid_endpoint",
  "invalid_response",
  "response_too_large",
  "compatibility_unverified",
  "stale_context",
]);

export function clearLegacyStartupKeys() {
  for (const key of LEGACY_STARTUP_KEYS) {
    globalThis.localStorage?.removeItem(key);
  }
}

export function isRetryableStartupError(
  code: string | null | undefined,
): boolean {
  return !!code && RETRYABLE_STARTUP_ERRORS.has(code);
}

export function reportServerId(report: CheckReport | undefined): string | null {
  const id =
    report?.connectionIdentity?.value?.server_id ??
    report?.discovery?.server?.server_id ??
    null;
  return id && id.length > 0 ? id : null;
}

function principalsEqual(
  left: Pick<AccessPrincipal, "type" | "id"> | null | undefined,
  right: Pick<AccessPrincipal, "type" | "id"> | null | undefined,
): boolean {
  if (!left && !right) return true;
  if (!left || !right) return false;
  return left.type === right.type && left.id === right.id;
}

function parseSavedStartupContext(raw: string): SavedStartupContext | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    const record = parsed as Record<string, unknown>;
    if (
      record.version !== 1 ||
      typeof record.connectionId !== "string" ||
      !record.connectionId ||
      typeof record.profileRevision !== "number" ||
      !Number.isInteger(record.profileRevision) ||
      record.profileRevision <= 0 ||
      typeof record.endpoint !== "string" ||
      !record.endpoint ||
      typeof record.serverId !== "string" ||
      !record.serverId ||
      (record.authentication !== "disabled" &&
        record.authentication !== "authenticated") ||
      (record.accessMode !== "disabled" && record.accessMode !== "enforced") ||
      typeof record.scopeId !== "string" ||
      !record.scopeId
    )
      return null;
    let principal: Pick<AccessPrincipal, "type" | "id"> | null = null;
    if (record.principal !== null) {
      if (!record.principal || typeof record.principal !== "object")
        return null;
      const p = record.principal as Record<string, unknown>;
      if (
        (p.type !== "user" && p.type !== "service") ||
        typeof p.id !== "string" ||
        !p.id
      )
        return null;
      principal = { type: p.type, id: p.id };
    }
    return {
      version: 1,
      connectionId: record.connectionId,
      profileRevision: record.profileRevision,
      endpoint: record.endpoint,
      serverId: record.serverId,
      authentication: record.authentication,
      accessMode: record.accessMode,
      principal,
      scopeId: record.scopeId,
    };
  } catch {
    return null;
  }
}

export function readSavedStartupContext(): SavedStartupContext | null {
  const raw = globalThis.localStorage?.getItem(STARTUP_CONTEXT_KEY);
  if (!raw) return null;
  const parsed = parseSavedStartupContext(raw);
  if (!parsed) globalThis.localStorage?.removeItem(STARTUP_CONTEXT_KEY);
  return parsed;
}

export function writeSavedStartupContext(context: SavedStartupContext) {
  globalThis.localStorage?.setItem(
    STARTUP_CONTEXT_KEY,
    JSON.stringify(context),
  );
}

export function clearSavedStartupContext(connectionId?: string) {
  if (!connectionId) {
    globalThis.localStorage?.removeItem(STARTUP_CONTEXT_KEY);
    return;
  }
  const existing = readSavedStartupContext();
  if (existing?.connectionId === connectionId) {
    globalThis.localStorage?.removeItem(STARTUP_CONTEXT_KEY);
  }
}

export function startupContextFromState(
  state: DesktopState | null,
): SavedStartupContext | null {
  if (!state) return null;
  const active = state.active;
  const scope = active?.scope;
  if (!active || !scope) return null;
  const profile = state.profiles.find(
    (item) => item.id === active.connectionId,
  );
  if (!profile) return null;
  const report = active.report;
  const identity = report.connectionIdentity?.value;
  // Require a durable deployment server_id; legacy servers have no durable deployment fence.
  if (!report.compatibilityVerified || !identity?.server_id) return null;
  return {
    version: 1,
    connectionId: profile.id,
    profileRevision: profile.revision,
    endpoint: connectionEndpointKey(profile.endpoint),
    serverId: identity.server_id,
    authentication: identity.authentication,
    accessMode: identity.access_mode,
    principal: identity.principal
      ? { type: identity.principal.type, id: identity.principal.id }
      : null,
    scopeId: scope.scope_id,
  };
}

export function matchesSavedIdentity(
  saved: SavedStartupContext,
  profile: ProfileView,
  report: CheckReport | undefined,
): boolean {
  if (!report) return false;
  if (
    profile.id !== saved.connectionId ||
    profile.revision !== saved.profileRevision ||
    connectionEndpointKey(profile.endpoint) !== saved.endpoint
  )
    return false;
  if (
    !report.compatibilityVerified ||
    report.liveness.value?.status !== "ok" ||
    report.liveness.error
  )
    return false;
  const identity = report.connectionIdentity?.value;
  if (!identity) return false;
  return (
    identity.server_id === saved.serverId &&
    identity.authentication === saved.authentication &&
    identity.access_mode === saved.accessMode &&
    principalsEqual(identity.principal, saved.principal)
  );
}

function discoveryDenialAllowsIdentityCheck(
  discovery: CheckReport["discovery"],
) {
  return (
    discovery?.status === "denied" && discovery.error?.code === "forbidden"
  );
}

export function classifyStartupCheck(
  saved: SavedStartupContext,
  profile: ProfileView,
  report: CheckReport | undefined,
  thrownCode?: string | null,
): StartupCheckOutcome {
  if (thrownCode) {
    if (isRetryableStartupError(thrownCode)) return "unreachable";
    if (thrownCode === "stale_context") return "identity_changed";
    return "unverifiable";
  }
  if (!report) return "unverifiable";
  if (matchesSavedIdentity(saved, profile, report)) return "matched";

  const observedServerId = reportServerId(report);
  if (observedServerId && observedServerId !== saved.serverId) {
    return "identity_changed";
  }
  const ci = report.connectionIdentity?.value;
  if (
    ci &&
    (ci.server_id !== saved.serverId ||
      ci.authentication !== saved.authentication ||
      ci.access_mode !== saved.accessMode ||
      !principalsEqual(ci.principal, saved.principal))
  ) {
    return "identity_changed";
  }
  const legacyIdentity = report.identity.value;
  if (
    legacyIdentity &&
    (!principalsEqual(legacyIdentity.principal, saved.principal) ||
      legacyIdentity.mode !== saved.accessMode)
  ) {
    return "identity_changed";
  }

  const discoveryStatus = report.discovery?.status;
  const identityCheckAllowed = discoveryDenialAllowsIdentityCheck(
    report.discovery,
  );
  if (
    discoveryStatus === "incompatible" ||
    discoveryStatus === "invalid" ||
    discoveryStatus === "missing" ||
    (discoveryStatus === "denied" && !identityCheckAllowed)
  ) {
    return "unverifiable";
  }
  const primaryCodes = [
    report.liveness.error?.code,
    identityCheckAllowed ? undefined : report.discovery?.error?.code,
  ].filter((code): code is NonNullable<typeof code> => Boolean(code));
  if (primaryCodes.some((code) => NON_RETRYABLE_STARTUP_ERRORS.has(code))) {
    return "unverifiable";
  }
  const discoveryUnavailable =
    discoveryStatus === "unavailable" ||
    primaryCodes.some((code) => RETRYABLE_STARTUP_ERRORS.has(code));
  // Native records compatibility_unverified on connectionIdentity whenever discovery could not run.
  const identityCodes = [
    report.connectionIdentity?.error?.code,
    report.identity.error?.code,
  ].filter(
    (code): code is NonNullable<typeof code> =>
      Boolean(code) &&
      !(discoveryUnavailable && code === "compatibility_unverified"),
  );
  if (identityCodes.some((code) => NON_RETRYABLE_STARTUP_ERRORS.has(code))) {
    return "unverifiable";
  }
  if (
    discoveryUnavailable ||
    identityCodes.some((code) => RETRYABLE_STARTUP_ERRORS.has(code))
  ) {
    return "unreachable";
  }
  return "unverifiable";
}

export async function refreshConnectionState(
  onState: (state: DesktopState) => void,
): Promise<DesktopState | null> {
  const next = await desktopApi.state().catch(() => null);
  if (next) onState(next);
  return next;
}

export function canonicalEndpoint(endpoint: string) {
  try {
    const url = new URL(endpoint);
    url.pathname = url.pathname.replace(/\/+$/, "") + "/";
    return url.href;
  } catch {
    return undefined;
  }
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

export function canAttemptOperation(
  report: CheckReport | undefined,
  operation: keyof typeof operations,
): boolean {
  return (
    !!report?.compatibilityVerified &&
    (report.supportedOperations.includes(operation) ||
      report.discovery?.operations[operation]?.status === "attemptable")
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

export function isActiveReportVerified(
  report: CheckReport | undefined,
): boolean {
  return (
    !!report &&
    report.compatibilityVerified &&
    report.liveness.value?.status === "ok" &&
    !report.liveness.error &&
    (!report.connectionIdentity || !!report.connectionIdentity.value)
  );
}

export function connectionProbeError(report: CheckReport) {
  const discovery = report.discovery;
  const discoveryError = discoveryDenialAllowsIdentityCheck(discovery)
    ? null
    : discovery?.error;
  return (
    report.liveness.error ??
    discoveryError ??
    report.connectionIdentity?.error ??
    report.identity.error
  );
}

export function checkReportFailure(
  report: CheckReport | undefined,
): ApiFailure | { code: string } | null {
  if (isActiveReportVerified(report)) return null;
  if (!report) return { code: "compatibility_unverified" };
  const error = connectionProbeError(report);
  if (error) return error;
  if (report.discovery?.status === "unavailable") {
    return { code: "network" };
  }
  if (report.discovery?.status === "denied") {
    return { code: "forbidden" };
  }
  return { code: "compatibility_unverified" };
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
