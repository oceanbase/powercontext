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

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { isTauri } from "@tauri-apps/api/core";
import { getCurrentWebview } from "@tauri-apps/api/webview";
import { resolvePreviewMode } from "./preview-mode";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { Brain, CircleCheck, Home, Server, Settings } from "lucide-react";
import { messages } from "./messages";
import { desktopApi } from "../shared/ipc";
import { opsApi } from "../shared/ops";
import type {
  DesktopState,
  OpsLocalModelStatusReply,
  ProfileView,
  ScopeDescriptor,
} from "../generated/ipc";
import logo from "../../../src-tauri/icons/brand.png";

import { TopBar } from "./TopBar";
import {
  ConnectionFailureEmptyState,
  Overview,
  QuickConnectDialog,
  SavedConnectionEmptyState,
  SpaceSelectionEmptyState,
  type StartupConnectionNotice,
  type QuickConnectResult,
} from "./Overview";
import { MemoryWorkspace } from "./MemoryWorkspace";
import {
  MemoryWriteRecovery,
  useMemorySubmissions,
} from "./memory-submissions";
import { SettingsPage } from "./SettingsPage";
import {
  loadDesktopPreferences,
  saveDesktopPreferences,
  supportsNativeDesktopPreferences,
  useServiceNotifications,
  type DesktopPreferences,
} from "./desktop-preferences";
import { useAgentDiscovery } from "./useAgentDiscovery";
import { DiscoveredAgents } from "./DiscoveredAgents";
import { ServiceAgentWorkspace } from "./ServiceAgentWorkspace";
import {
  LocalServiceDeploymentDialog,
  type LocalServiceAction,
  type LocalServiceRecovery,
} from "./LocalServiceDeploymentDialog";
import {
  connectionError,
  connectionErrorCode,
  connectionMessages,
} from "./connection-messages";
import { ErrorFeedback } from "./ErrorFeedback";
import { PageFeedback } from "@/components/ui/feedback";
import { ActionNotification } from "@/components/ui/action-notification";
import {
  activeCheckReport,
  canonicalEndpoint,
  checkReportFailure,
  classifyStartupCheck,
  clearLegacyStartupKeys,
  clearSavedStartupContext,
  connectionCheckReport,
  connectionEndpointKey,
  isActiveReportVerified,
  isRetryableStartupError,
  matchesSavedIdentity,
  canAttemptOperation,
  readSavedStartupContext,
  refreshConnectionState,
  startupContextFromState,
  writeSavedStartupContext,
} from "./context";
import { useConfirmation } from "./useConfirmation";
import {
  previewDesktopState,
  previewDataScopeId,
  previewDisconnectedState,
  previewEmptyScopeId,
  previewLocalConnectionId,
  previewRemoteConnectionId,
  previewServiceAgents,
} from "./preview-data";
import { buildServiceAgentWorkspaceModel } from "./service-agent-model";
import { Button } from "@/components/ui/button";
import {
  CreateSpaceDialog,
  RenameSpaceDialog,
  renameTarget,
  type PendingCreations,
  type PendingRenames,
} from "./SpaceDialogs";
export { CreateSpaceDialog, RenameSpaceDialog };
import {
  canShowStartupGuide,
  getProgressiveGuideStep,
  hasAnyConfiguredModel,
  ProgressiveSetupGuide,
  StartupSuccessNotification,
  type ProgressiveGuideStep,
} from "./ProgressiveSetupGuide";

function WindowControls({
  language,
}: {
  language: DesktopPreferences["language"];
}) {
  if (!isTauri()) return null;
  return (
    <div className="window-controls">
      <button
        type="button"
        aria-label={language === "zh" ? "关闭窗口" : "Close window"}
        onClick={() => void getCurrentWindow().close()}
      >
        <svg
          className="window-control-icon"
          viewBox="0 0 12 12"
          aria-hidden="true"
        >
          <path d="M3.25 3.25 8.75 8.75M8.75 3.25 3.25 8.75" />
        </svg>
      </button>
      <button
        type="button"
        aria-label={language === "zh" ? "最小化窗口" : "Minimize window"}
        onClick={() => void getCurrentWindow().minimize()}
      >
        <svg
          className="window-control-icon"
          viewBox="0 0 12 12"
          aria-hidden="true"
        >
          <path d="M3 6h6" />
        </svg>
      </button>
      <button
        type="button"
        aria-label={language === "zh" ? "最大化窗口" : "Maximize window"}
        onClick={() => void getCurrentWindow().toggleMaximize()}
      >
        <svg
          className="window-control-icon window-control-icon-maximize"
          viewBox="0 0 12 12"
          aria-hidden="true"
        >
          <path d="M2.75 2.75H7.7L2.75 7.7ZM9.25 9.25H4.3l4.95-4.95Z" />
        </svg>
      </button>
    </div>
  );
}

type Page = "home" | "connections" | "memories" | "settings";
export function App() {
  const usesNativeWindowControls =
    document.documentElement.dataset.platform === "macos";
  const [preferences, setPreferences] = useState(loadDesktopPreferences);
  const { language, theme, zoom } = preferences;
  const [zoomFailed, setZoomFailed] = useState(false);
  function updatePreference<Key extends keyof DesktopPreferences>(
    key: Key,
    value: DesktopPreferences[Key],
  ) {
    setPreferences((current) => {
      const next = { ...current, [key]: value };
      saveDesktopPreferences(next);
      return next;
    });
  }
  const [page, setPage] = useState<Page>("home");
  const [settingsDiagnosticsOpen, setSettingsDiagnosticsOpen] = useState(false);
  const [menu, setMenu] = useState(false);
  const [startOnLogin, setStartOnLogin] = useState(
    () => globalThis.localStorage?.getItem("start-on-login") === "true",
  );
  const [startupDisabledByUser, setStartupDisabledByUser] = useState(
    () =>
      globalThis.localStorage?.getItem("startup-disabled-by-user") === "true",
  );
  const [configuredModels, setConfiguredModels] = useState({
    generation: false,
    embedding: false,
  });
  const [localModelStatus, setLocalModelStatus] =
    useState<OpsLocalModelStatusReply | null>(null);
  const localModelStatusRequest = useRef(0);
  const [previousGuideEndedAt, setPreviousGuideEndedAt] = useState<
    number | null
  >(() => {
    const stored = globalThis.localStorage?.getItem("guide-last-ended-at");
    return stored ? Number(stored) : null;
  });
  const [guideClock, setGuideClock] = useState(() => Date.now());
  const [dismissedGuideStep, setDismissedGuideStep] =
    useState<ProgressiveGuideStep>(null);
  const [startupGuideDismissCount, setStartupGuideDismissCount] = useState(() =>
    Math.min(
      2,
      Math.max(
        0,
        Number(
          globalThis.localStorage?.getItem("startup-guide-dismiss-count") ?? 0,
        ) || 0,
      ),
    ),
  );
  const [startupGuideDismissedAt, setStartupGuideDismissedAt] = useState<
    number | null
  >(() => {
    const stored = globalThis.localStorage?.getItem(
      "startup-guide-dismissed-at",
    );
    return stored ? Number(stored) : null;
  });
  const [startupSuccessVisible, setStartupSuccessVisible] = useState(false);
  const [modelConfigurationRequest, setModelConfigurationRequest] = useState<
    "generation" | "embedding" | null
  >(null);
  const [desktop, setDesktop] = useState<DesktopState | null>(null);
  const browserPreviewState = resolvePreviewMode(
    import.meta.env.DEV,
    import.meta.env.MODE,
    globalThis.location?.search ?? "",
  );
  const browserPreviewMode = browserPreviewState !== null;
  const browserPreviewConnected =
    browserPreviewState === "connected" ||
    browserPreviewState === "remote-only" ||
    browserPreviewState === "local-only";
  const previewMode = browserPreviewMode;
  const discovery = useAgentDiscovery(page, previewMode);
  const [previewConnected, setPreviewConnected] = useState(
    browserPreviewConnected,
  );
  const [previewConnectionId, setPreviewConnectionId] = useState(
    browserPreviewState === "remote-only"
      ? previewRemoteConnectionId
      : previewLocalConnectionId,
  );
  const [previewScopeId, setPreviewScopeId] = useState(
    browserPreviewConnected ? previewDataScopeId : previewEmptyScopeId,
  );
  const [previewCustomScopes, setPreviewCustomScopes] = useState<
    Record<string, ScopeDescriptor>
  >({});
  const displayedDesktop = useMemo(() => {
    if (!previewMode) return desktop;
    if (!previewConnected) return previewDisconnectedState(desktop);
    const base = previewDesktopState(
      desktop,
      language,
      previewConnectionId,
      previewScopeId,
      browserPreviewState === "remote-only" &&
        previewConnectionId === previewRemoteConnectionId
        ? [previewRemoteConnectionId]
        : browserPreviewState === "local-only"
          ? [previewLocalConnectionId]
          : undefined,
    );
    const customScope = previewCustomScopes[previewScopeId];
    return customScope && base.active
      ? { ...base, active: { ...base.active, scope: customScope } }
      : base;
  }, [
    desktop,
    language,
    previewConnected,
    previewConnectionId,
    previewCustomScopes,
    previewMode,
    previewScopeId,
    browserPreviewState,
  ]);
  const currentState = useRef<DesktopState | null>(null);
  const [nativeError, setNativeError] = useState<unknown>(null);
  const [stateError, setStateError] = useState<unknown>(null);
  const [stateLoading, setStateLoading] = useState(true);
  const [startupRestoring, setStartupRestoring] = useState(false);
  const [startupNotice, setStartupNotice] =
    useState<StartupConnectionNotice | null>(null);
  const stateRequest = useRef(0);
  const [dirty, setDirty] = useState(false);
  // Keep interrupted drafts and unresolved writes in memory across reconnections.
  const [pendingCreations] = useState<PendingCreations>(() => new Map());
  const [pendingRenames] = useState<PendingRenames>(() => new Map());
  const [scopeOutcomeUnknown, setScopeOutcomeUnknown] = useState(false);
  const [createScopeOpen, setCreateScopeOpen] = useState(false);
  const [renameScopeOpen, setRenameScopeOpen] = useState(false);
  const latestDirty = useRef(false);
  const updateDirty = useCallback((value: boolean) => {
    latestDirty.current = value;
    setDirty(value);
  }, []);
  const [localServiceAction, setLocalServiceAction] =
    useState<LocalServiceAction | null>(null);
  const [localServiceRevision, setLocalServiceRevision] = useState(0);
  const [localServiceDialogOpen, setLocalServiceDialogOpen] = useState(false);
  const localServiceTrigger = useRef<HTMLElement | null>(null);
  const retainedLocalRestart = useRef<LocalServiceRecovery | null>(null);
  function openLocalService(action?: LocalServiceAction) {
    localServiceTrigger.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    if (action) setLocalServiceAction((current) => current ?? action);
    setLocalServiceDialogOpen(true);
  }
  function openLocalSetup() {
    if (!contextSwitchPending) openLocalService({ kind: "setup" });
  }
  const [quickConnect, setQuickConnect] = useState<{
    dialog: { fromServices: boolean; open: boolean; pending: boolean } | null;
    result: QuickConnectResult | null;
    retryProfile: ProfileView | null;
  }>({ dialog: null, result: null, retryProfile: null });
  const dialogVisible = useRef(false);
  const currentPage = useRef(page);
  currentPage.current = page;
  const quickConnectInFlight = useRef(false);
  const quickConnectDialog = quickConnect.dialog;
  const quickConnectPending = quickConnectDialog?.pending ?? false;
  const [connectionSelection, setConnectionSelection] = useState<{
    id: string;
    request: number;
  } | null>(null);
  const [pendingConnections, setPendingConnections] = useState(0);
  const pendingConnectionsRef = useRef(0);
  const contextPending = pendingConnections > 0;
  const contextSwitchPending = contextPending || quickConnectPending;
  function connectionPending(pending: boolean) {
    // Pending operations may finish after their editor has unmounted.
    pendingConnectionsRef.current += pending ? 1 : -1;
    setPendingConnections((current) => current + (pending ? 1 : -1));
  }
  useEffect(() => {
    const requestId = ++localModelStatusRequest.current;
    if (previewMode) {
      setLocalModelStatus(null);
      return;
    }
    let cancelled = false;
    void opsApi
      .localModelStatus()
      .then((reply) => {
        if (cancelled || requestId !== localModelStatusRequest.current) return;
        if (reply.outcome === "succeeded") {
          setLocalModelStatus(reply);
          setConfiguredModels({
            generation: Boolean(reply.generation?.configured),
            embedding: Boolean(reply.embedding?.configured),
          });
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [previewMode]);

  const handleLocalModelStatusChange = useCallback(
    (next: OpsLocalModelStatusReply) => {
      ++localModelStatusRequest.current;
      setLocalModelStatus(next);
      setConfiguredModels({
        generation: Boolean(next.generation?.configured),
        embedding: Boolean(next.embedding?.configured),
      });
    },
    [],
  );

  const receiveState = useCallback(
    (
      next: DesktopState,
      options?: { preserveStartupContext?: boolean },
      fromQuickConnect = false,
    ) => {
      const previous = currentState.current;
      if (
        (quickConnectInFlight.current && !fromQuickConnect) ||
        (previous && next.generation < previous.generation)
      )
        return false;
      currentState.current = next;
      setDesktop(next);
      setQuickConnect((current) => {
        if (!current.retryProfile) return current;
        const latest =
          next.profiles.find(
            (profile) => profile.id === current.retryProfile?.id,
          ) ?? null;
        return latest === current.retryProfile
          ? current
          : { ...current, retryProfile: latest };
      });
      if (next.active && !previous?.active) {
        setNativeError(null);
        setScopeOutcomeUnknown(false);
      }
      if (!previewMode) {
        if (next.active?.scope) {
          const binding = startupContextFromState(next);
          if (binding) writeSavedStartupContext(binding);
          else clearSavedStartupContext();
          setStartupNotice(null);
        } else if (next.active) {
          const stored = readSavedStartupContext();
          if (stored && stored.connectionId !== next.active.connectionId) {
            clearSavedStartupContext(stored.connectionId);
          }
          if (
            previous?.active?.connectionId &&
            previous.active.connectionId !== next.active.connectionId
          ) {
            clearSavedStartupContext(previous.active.connectionId);
            setStartupNotice(null);
          } else if (previous?.active?.scope) {
            clearSavedStartupContext(previous.active.connectionId);
            setStartupNotice(null);
          }
        } else if (!options?.preserveStartupContext) {
          const stored = readSavedStartupContext();
          if (stored) {
            const matched = next.profiles.find(
              (candidate) => candidate.id === stored.connectionId,
            );
            if (
              !matched ||
              matched.revision !== stored.profileRevision ||
              connectionEndpointKey(matched.endpoint) !== stored.endpoint ||
              previous?.active?.connectionId === stored.connectionId
            ) {
              clearSavedStartupContext(stored.connectionId);
              setStartupNotice((current) =>
                current?.kind === "unreachable" &&
                current.profileId === stored.connectionId
                  ? null
                  : current,
              );
            }
          }
          if (previous?.active) {
            setStartupNotice(
              next.profiles.length > 0
                ? {
                    kind: "confirm",
                    reason: "confirm_saved",
                    preferredProfileId: previous.active.connectionId,
                  }
                : null,
            );
          } else if (next.profiles.length === 0) {
            setStartupNotice(null);
          }
        }
      }
      if (previewMode && next.active?.connectionId.startsWith("preview-")) {
        setPreviewConnected(true);
        setPreviewConnectionId(next.active.connectionId);
        setPreviewScopeId(next.active.scope?.scope_id ?? previewEmptyScopeId);
      }
      return true;
    },
    [previewMode],
  );
  const supersedeStartupLoad = useCallback(() => {
    stateRequest.current++;
    setStateLoading(false);
    setStartupRestoring(false);
    setStateError(null);
  }, []);
  const receiveUserState = useCallback(
    (next: DesktopState, readError?: unknown) => {
      supersedeStartupLoad();
      const accepted = receiveState(next);
      if (
        accepted &&
        readError != null &&
        !next.active &&
        next.retryGeneration === undefined
      )
        setNativeError(readError);
      return accepted;
    },
    [receiveState, supersedeStartupLoad],
  );
  const receiveSpaceState = useCallback(
    (next: DesktopState, uncertain = false) => {
      if (!receiveUserState(next) || next.active) return;
      setCreateScopeOpen(false);
      setRenameScopeOpen(false);
      setScopeOutcomeUnknown(uncertain);
    },
    [receiveUserState],
  );
  function finishLocalSetup() {
    setLocalServiceAction(null);
    setLocalServiceDialogOpen(false);
    setPage("home");
    setMenu(false);
  }
  async function connectManagedLocalService(generation: number) {
    if (!(await confirmSwitch())) return false;
    connectionPending(true);
    try {
      if (!receiveUserState(await opsApi.connect(generation)))
        throw { code: "stale_context" };
      return true;
    } catch (error) {
      await refreshConnectionState(receiveUserState);
      throw error;
    } finally {
      connectionPending(false);
    }
  }
  function prepareLocalRestartRecovery(endpoint: string) {
    const current = currentState.current;
    const active = current?.active;
    const profile = current?.profiles.find(
      (item) => item.id === active?.connectionId,
    );
    const target = canonicalEndpoint(endpoint);
    if (
      !active?.scope ||
      !profile ||
      profile.authentication !== "unauthenticated_loopback" ||
      profile.caPem !== null ||
      !target ||
      canonicalEndpoint(profile.endpoint) !== target
    )
      return;

    const generation = active.generation;
    const scopeId = active.scope.scope_id;
    return async () => {
      const superseded = () => {
        const selected = currentState.current?.active;
        return (
          pendingConnectionsRef.current > 0 ||
          (selected != null && selected.generation !== generation)
        );
      };
      if (superseded()) return;
      if (!(await confirmSwitch())) throw { code: "cancelled" };
      if (superseded()) return;
      connectionPending(true);
      try {
        const next = await desktopApi.retryConnection(generation, true);
        if (
          !receiveUserState(next) ||
          next.active?.connectionId !== profile.id ||
          next.active.scope?.scope_id !== scopeId
        )
          throw { code: "stale_context" };
      } catch (error) {
        await refreshConnectionState(receiveUserState);
        throw error;
      } finally {
        connectionPending(false);
      }
    };
  }
  const memorySubmissions = useMemorySubmissions();
  const { confirm, confirmation } = useConfirmation(language);
  async function confirmSwitch() {
    if (
      latestDirty.current &&
      !(await confirm(connectionMessages[language].discard))
    )
      return false;
    return true;
  }
  const active = displayedDesktop?.active;
  const activeProfile = displayedDesktop?.profiles.find(
    (p) => p.id === active?.connectionId,
  );
  const activeReport = activeCheckReport(displayedDesktop);
  const canCreateSpace =
    previewMode ||
    canAttemptOperation(displayedDesktop?.active?.report, "create_scope");
  const canUpdateSpace =
    previewMode ||
    canAttemptOperation(displayedDesktop?.active?.report, "update_scope");
  const activeCheckFailed =
    !!active && !active.scope && !isActiveReportVerified(active.report);
  const activeWithoutSpace =
    !!active && !active.scope && isActiveReportVerified(active.report);
  const canChooseSpace =
    !!activeProfile && canAttemptOperation(active?.report, "get_scope");
  const shouldChooseSavedConnection =
    !stateLoading &&
    !!displayedDesktop?.profiles.length &&
    !active &&
    displayedDesktop.retryGeneration === undefined &&
    !(page === "memories" && quickConnect.retryProfile);
  const systemNotifications = useServiceNotifications(
    supportsNativeDesktopPreferences() && !previewMode
      ? displayedDesktop?.active?.generation
      : undefined,
    language,
  );
  const heading = useRef<HTMLHeadingElement>(null);
  const localServerHeading = useRef<HTMLHeadingElement>(null);
  const settingsSection = useRef<"local-server" | undefined>(undefined);
  const scopeReturnFocus = useRef<HTMLElement | null>(null);
  const quickConnectTrigger = useRef<HTMLElement | null>(null);
  const t = messages[language];
  async function openQuickConnect() {
    const focused = document.activeElement;
    if (
      quickConnectDialog ||
      contextSwitchPending ||
      (dirty && !(await confirmSwitch()))
    )
      return;
    dialogVisible.current = true;
    quickConnectTrigger.current =
      focused instanceof HTMLElement && focused !== document.body
        ? focused
        : null;
    setQuickConnect((current) => ({
      ...current,
      dialog: {
        fromServices: page === "connections",
        open: true,
        pending: false,
      },
      result: null,
    }));
  }
  function startQuickConnect() {
    supersedeStartupLoad();
    quickConnectInFlight.current = true;
    setNativeError(null);
    setQuickConnect((current) =>
      current.dialog
        ? {
            ...current,
            dialog: { ...current.dialog, pending: true },
            result: null,
          }
        : current,
    );
  }
  function closeQuickConnect() {
    dialogVisible.current = false;
    setQuickConnect((current) => ({
      ...current,
      dialog: current.dialog?.pending
        ? { ...current.dialog, open: false }
        : null,
    }));
  }
  function finishQuickConnect(result: QuickConnectResult) {
    quickConnectInFlight.current = false;
    if (
      result.kind === "success" &&
      result.needsSpace &&
      dialogVisible.current &&
      currentPage.current === "connections"
    )
      void navigate("home");
    if (result.kind === "success") dialogVisible.current = false;
    setQuickConnect((current) => {
      const retryProfile = result.kind === "error" ? result.savedProfile : null;
      if (result.kind === "error" && current.dialog?.open)
        return {
          ...current,
          dialog: { ...current.dialog, pending: false },
          retryProfile,
        };
      return { dialog: null, result, retryProfile };
    });
  }
  async function loadState() {
    const request = ++stateRequest.current;
    const previous = currentState.current;
    setStateLoading(true);
    setStartupRestoring(false);
    setStateError(null);
    setNativeError(null);
    try {
      const next = await desktopApi.state();
      if (request !== stateRequest.current) return;
      const current = currentState.current;
      // A passive read can arrive after a more recent check or profile edit.
      if (
        current &&
        current !== previous &&
        next.generation <= current.generation
      )
        return;
      if (
        next.active ||
        next.retryGeneration !== undefined ||
        next.profiles.length === 0
      ) {
        setStartupNotice(null);
        receiveState(next);
        return;
      }
      const saved = readSavedStartupContext();
      if (!saved) {
        receiveState(next);
        setStartupNotice({
          kind: "confirm",
          reason: "confirm_saved",
          preferredProfileId: next.profiles[0]?.id,
        });
        return;
      }
      const profile = next.profiles.find(
        (candidate) => candidate.id === saved.connectionId,
      );
      if (!profile) {
        clearSavedStartupContext();
        receiveState(next);
        setStartupNotice({
          kind: "confirm",
          reason: "confirm_saved",
          preferredProfileId: next.profiles[0]?.id,
        });
        return;
      }
      if (
        profile.revision !== saved.profileRevision ||
        connectionEndpointKey(profile.endpoint) !== saved.endpoint
      ) {
        clearSavedStartupContext(profile.id);
        receiveState(next);
        setStartupNotice({
          kind: "confirm",
          reason: "endpoint_changed",
          preferredProfileId: profile.id,
        });
        return;
      }
      if (
        profile.authentication === "bearer" &&
        profile.credentialState === "missing"
      ) {
        clearSavedStartupContext(profile.id);
        receiveState(next);
        setStartupNotice({
          kind: "confirm",
          reason: "credential_missing",
          preferredProfileId: profile.id,
        });
        return;
      }

      // Probe without activating so a mismatched service never becomes active.
      setStartupRestoring(true);
      let probed: DesktopState | undefined;
      let probeError: unknown = null;
      try {
        probed = await desktopApi.check(profile.id, false);
      } catch (error) {
        probeError = error;
      }
      if (request !== stateRequest.current) return;
      const probedProfile =
        probed?.profiles.find((candidate) => candidate.id === profile.id) ??
        profile;
      const report = probed
        ? connectionCheckReport(probed, profile.id)
        : undefined;
      const outcome = classifyStartupCheck(
        saved,
        probedProfile,
        report,
        connectionErrorCode(probeError),
      );
      if (outcome !== "matched") {
        if (outcome === "unreachable") {
          receiveState(probed ?? next, { preserveStartupContext: true });
          setStartupNotice({
            kind: "unreachable",
            profileId: profile.id,
            error: probeError,
          });
        } else {
          clearSavedStartupContext(profile.id);
          receiveState(probed ?? next);
          setStartupNotice({
            kind: "confirm",
            reason:
              outcome === "identity_changed"
                ? "identity_changed"
                : "unverifiable",
            preferredProfileId: profile.id,
          });
        }
        return;
      }

      let activated: DesktopState;
      try {
        activated = await desktopApi.check(profile.id, true);
      } catch (error) {
        if (request !== stateRequest.current) return;
        const code = connectionErrorCode(error);
        if (isRetryableStartupError(code)) {
          receiveState(probed ?? next, { preserveStartupContext: true });
          setStartupNotice({
            kind: "unreachable",
            profileId: profile.id,
            error,
          });
        } else {
          clearSavedStartupContext(profile.id);
          receiveState(probed ?? next);
          setStartupNotice({
            kind: "confirm",
            reason:
              code === "stale_context" ? "identity_changed" : "unverifiable",
            preferredProfileId: profile.id,
          });
        }
        return;
      }
      if (request !== stateRequest.current) {
        if (activated.active?.connectionId === profile.id) {
          const cleanupRequest = stateRequest.current;
          const cleanupGeneration = currentState.current?.generation ?? 0;
          const cleanupStillCurrent = () =>
            stateRequest.current === cleanupRequest &&
            (currentState.current?.generation ?? 0) === cleanupGeneration &&
            pendingConnectionsRef.current === 0 &&
            !quickConnectInFlight.current;
          const activeConflict =
            currentState.current?.active != null &&
            (currentState.current.active.connectionId !== profile.id ||
              currentState.current.active.generation !==
                activated.active.generation);
          if (
            activeConflict ||
            pendingConnectionsRef.current > 0 ||
            quickConnectInFlight.current
          ) {
            return;
          }
          const current = await desktopApi.state().catch(() => null);
          if (!cleanupStillCurrent()) return;
          if (
            current?.active?.connectionId === profile.id &&
            current.active.generation === activated.active.generation
          ) {
            try {
              const cleared = await desktopApi.disconnect();
              if (cleared && cleanupStillCurrent()) {
                receiveState(cleared);
              }
            } catch (disconnectError) {
              if (cleanupStillCurrent()) {
                setNativeError(disconnectError);
                await refreshConnectionState(receiveState);
              }
            }
          }
        }
        return;
      }

      const ownedProfileId = profile.id;
      async function disconnectOwnedActivation(
        refreshed: DesktopState | null,
      ): Promise<DesktopState | null> {
        const ownsActive =
          refreshed != null
            ? refreshed.active?.connectionId === ownedProfileId &&
              refreshed.active.generation === activated.active?.generation
            : activated.active?.connectionId === ownedProfileId;
        if (
          !ownsActive ||
          request !== stateRequest.current ||
          pendingConnectionsRef.current > 0 ||
          quickConnectInFlight.current
        ) {
          return refreshed ?? { ...activated, active: null };
        }
        try {
          const disconnected = await desktopApi.disconnect();
          if (
            request !== stateRequest.current ||
            pendingConnectionsRef.current > 0 ||
            quickConnectInFlight.current
          ) {
            return null;
          }
          return (
            disconnected ??
            (refreshed && !refreshed.active
              ? refreshed
              : { ...activated, active: null })
          );
        } catch (disconnectError) {
          if (request !== stateRequest.current) return null;
          setNativeError(disconnectError);
          const authoritative = await desktopApi.state().catch(() => null);
          if (request !== stateRequest.current) return null;
          return authoritative ?? refreshed ?? activated;
        }
      }

      const activatedProfile =
        activated.profiles.find((candidate) => candidate.id === profile.id) ??
        profile;
      const activatedReport =
        activated.active?.connectionId === profile.id
          ? activated.active.report
          : connectionCheckReport(activated, profile.id);
      if (
        !activated.active ||
        activated.active.connectionId !== profile.id ||
        !matchesSavedIdentity(saved, activatedProfile, activatedReport)
      ) {
        const postOutcome = classifyStartupCheck(
          saved,
          activatedProfile,
          activatedReport,
        );
        const safeState = activated.active
          ? await disconnectOwnedActivation(null)
          : activated;
        if (!safeState || request !== stateRequest.current) return;
        if (postOutcome === "unreachable") {
          receiveState(safeState, { preserveStartupContext: true });
          setStartupNotice({ kind: "unreachable", profileId: profile.id });
        } else {
          clearSavedStartupContext(profile.id);
          receiveState(safeState);
          setStartupNotice({
            kind: "confirm",
            reason:
              postOutcome === "identity_changed"
                ? "identity_changed"
                : "unverifiable",
            preferredProfileId: profile.id,
          });
        }
        return;
      }

      if (!canAttemptOperation(activated.active.report, "get_scope")) {
        clearSavedStartupContext(profile.id);
        receiveState(activated);
        setStartupNotice({ kind: "space_changed" });
        return;
      }

      try {
        const selected = await desktopApi.selectScope(
          activated.active.generation,
          saved.scopeId,
        );
        if (request !== stateRequest.current) return;
        setStartupNotice(null);
        receiveState(selected);
      } catch (scopeError) {
        if (request !== stateRequest.current) return;
        const code = connectionErrorCode(scopeError);
        const refreshed = await desktopApi.state().catch(() => null);
        if (request !== stateRequest.current) return;
        const ownsActive =
          refreshed?.active?.connectionId === profile.id &&
          refreshed.active.generation === activated.active.generation;
        if (code === "forbidden" || code === "not_found") {
          clearSavedStartupContext(profile.id);
          if (ownsActive && refreshed) {
            receiveState(refreshed);
            setStartupNotice({ kind: "space_changed" });
          } else {
            receiveState(refreshed ?? { ...activated, active: null });
            setStartupNotice({
              kind: "confirm",
              reason: "unverifiable",
              preferredProfileId: profile.id,
            });
          }
        } else if (isRetryableStartupError(code)) {
          const safeState = await disconnectOwnedActivation(refreshed);
          if (!safeState || request !== stateRequest.current) return;
          receiveState(safeState, { preserveStartupContext: true });
          setStartupNotice({
            kind: "unreachable",
            profileId: profile.id,
            error: scopeError,
          });
        } else {
          clearSavedStartupContext(profile.id);
          const safeState = await disconnectOwnedActivation(refreshed);
          if (!safeState || request !== stateRequest.current) return;
          receiveState(safeState);
          setStartupNotice({
            kind: "confirm",
            reason:
              code === "stale_context" ? "identity_changed" : "unverifiable",
            preferredProfileId: profile.id,
          });
        }
      }
    } catch (error) {
      if (request === stateRequest.current && currentState.current === previous)
        setStateError(error);
    } finally {
      if (request === stateRequest.current) {
        setStateLoading(false);
        setStartupRestoring(false);
      }
    }
  }
  useEffect(() => {
    if (browserPreviewMode) {
      setStateLoading(false);
      setStateError(null);
      return;
    }
    clearLegacyStartupKeys();
    void loadState();
  }, []);
  useEffect(() => {
    document.documentElement.lang = language === "zh" ? "zh-CN" : "en";
    if (isTauri()) void desktopApi.setMenuLanguage?.(language);
  }, [language]);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);
  useEffect(() => {
    const scale = Number(zoom) / 100;
    if (!isTauri()) {
      if (!browserPreviewMode) return;
      const style = document.documentElement.style;
      style.zoom = String(scale);
      return () => style.removeProperty("zoom");
    }
    let current = true;
    void getCurrentWebview()
      .setZoom(scale)
      .then(
        () => {
          if (current) setZoomFailed(false);
        },
        () => {
          if (current) setZoomFailed(true);
        },
      );
    return () => {
      current = false;
    };
  }, [browserPreviewMode, zoom]);
  useEffect(() => {
    const timer = globalThis.setInterval(
      () => setGuideClock(Date.now()),
      30_000,
    );
    return () => globalThis.clearInterval(timer);
  }, []);
  useLayoutEffect(() => {
    const localServer =
      page === "connections" && settingsSection.current === "local-server";
    const target = localServer ? localServerHeading.current : heading.current;
    target?.focus();
    if (localServer) target?.scrollIntoView?.({ block: "start" });
  }, [page, connectionSelection]);
  async function navigate(
    next: Page,
    target?: {
      section?: "local-server";
      profileId?: string;
      diagnostics?: boolean;
    },
  ) {
    if (
      next === page &&
      target?.profileId === undefined &&
      target?.diagnostics === undefined
    ) {
      if (next === "settings" && settingsDiagnosticsOpen) {
        setSettingsDiagnosticsOpen(false);
        setMenu(false);
      }
      return;
    }
    if (!(await confirmSwitch())) return;
    settingsSection.current = target?.section;
    setSettingsDiagnosticsOpen(
      next === "settings" ? Boolean(target?.diagnostics) : false,
    );
    setConnectionSelection((current) =>
      target?.profileId === undefined
        ? null
        : { id: target.profileId, request: (current?.request ?? 0) + 1 },
    );
    setPage(next);
    setMenu(false);
  }
  async function activateConnection(profileId: string) {
    const active = displayedDesktop?.active;
    if (
      contextSwitchPending ||
      (active?.connectionId === profileId && active.scope) ||
      !(await confirmSwitch())
    )
      return false;
    if (previewMode && profileId.startsWith("preview-")) {
      setPreviewConnectionId(profileId);
      setPreviewScopeId(previewEmptyScopeId);
      return true;
    }
    supersedeStartupLoad();
    connectionPending(true);
    setNativeError(null);
    setQuickConnect((current) => ({ ...current, result: null }));
    try {
      const checked = await desktopApi.check(profileId, true);
      if (!receiveState(checked)) return false;
      if (
        checked.active?.connectionId !== profileId ||
        !isActiveReportVerified(checked.active.report)
      ) {
        throw (
          checkReportFailure(
            checked.active?.connectionId === profileId
              ? checked.active.report
              : connectionCheckReport(checked, profileId),
          ) ?? {
            code: "compatibility_unverified",
          }
        );
      }
      if (!checked.active.scope) clearSavedStartupContext(profileId);
      setStartupNotice(null);
      return true;
    } catch (error) {
      setNativeError(error);
      await refreshConnectionState(receiveState);
      return false;
    } finally {
      connectionPending(false);
    }
  }
  async function selectScope(generation: number, scopeId: string) {
    if (!(await confirmSwitch())) return;
    if (previewMode && scopeId.startsWith("preview-")) {
      setPreviewScopeId(scopeId);
      return;
    }
    if (currentState.current?.active?.generation !== generation)
      throw { code: "stale_context" };
    if (contextPending || quickConnectPending) throw { code: "busy" };
    supersedeStartupLoad();
    connectionPending(true);
    setNativeError(null);
    try {
      const selected = await desktopApi.selectScope(generation, scopeId);
      if (!receiveState(selected)) throw { code: "stale_context" };
    } catch (error) {
      await refreshConnectionState(receiveState);
      throw error;
    } finally {
      connectionPending(false);
    }
  }
  const ready = activeReport?.readiness.value?.status === "ready";
  const localServiceReady =
    ready &&
    !!activeProfile &&
    (activeProfile.endpoint.includes("127.0.0.1") ||
      activeProfile.endpoint.includes("localhost"));
  const serviceAgentModel = useMemo(
    () =>
      buildServiceAgentWorkspaceModel(displayedDesktop, {
        simulated: previewMode,
        agentsByServiceId: previewMode
          ? previewServiceAgents(language)
          : undefined,
      }),
    [displayedDesktop, language, previewMode],
  );
  const localAgentConfigured = serviceAgentModel.services.some(
    (service) => service.kind === "local" && service.agents.length > 0,
  );
  const startupPrerequisitesMet = localServiceReady && localAgentConfigured;
  const startupGuideAllowed = canShowStartupGuide({
    prerequisitesMet: startupPrerequisitesMet,
    startOnLogin,
    disabledByUser: startupDisabledByUser,
    dismissCount: startupGuideDismissCount,
    dismissedAt: startupGuideDismissedAt,
    now: guideClock,
  });
  const progressiveGuideStep = getProgressiveGuideStep({
    prerequisitesMet: startupPrerequisitesMet,
    startupGuideAllowed,
    anyModelConfigured: hasAnyConfiguredModel(configuredModels),
    previousGuideEndedAt,
    now: guideClock,
  });
  const visibleGuideStep =
    progressiveGuideStep === dismissedGuideStep ? null : progressiveGuideStep;
  return (
    <div className="app">
      <a className="skip" href="#main">
        {t.skip}
      </a>
      <header className="mobile-bar">
        {!usesNativeWindowControls && <WindowControls language={language} />}
        <span data-tauri-drag-region>PowerContext</span>
        <div
          className="window-drag-handle"
          data-tauri-drag-region
          aria-hidden="true"
        />
        <Button
          variant="ghost"
          size="sm"
          aria-expanded={menu}
          aria-controls="navigation"
          onClick={() => setMenu(!menu)}
        >
          {t.menu}
        </Button>
      </header>
      <aside id="navigation" className={menu ? "sidebar open" : "sidebar"}>
        <div className="window-chrome">
          {!usesNativeWindowControls && <WindowControls language={language} />}
          <div
            className="window-drag-handle"
            data-tauri-drag-region
            aria-hidden="true"
          />
        </div>
        <div className="brand" data-tauri-drag-region="deep">
          <img src={logo} alt="" />
          <strong>PowerContext</strong>
          <span className="brand-sub">{t.brandSub}</span>
        </div>
        <nav aria-label={t.menu}>
          {(
            [
              ["home", Home],
              ["memories", Brain],
              ["connections", Server],
            ] as const
          ).map(([item, Icon]) => (
            <Button
              variant="navigation"
              size="sm"
              key={item}
              aria-current={page === item ? "page" : undefined}
              onClick={() => navigate(item)}
            >
              <Icon className="nav-symbol" aria-hidden="true" />
              {t[item]}
            </Button>
          ))}
        </nav>
        <div className="sidebar-bottom">
          <Button
            variant="navigation"
            size="sm"
            aria-current={page === "settings" ? "page" : undefined}
            onClick={() => navigate("settings")}
          >
            <Settings className="nav-symbol" aria-hidden="true" />
            {t.settings}
          </Button>
        </div>
      </aside>
      <div className="content">
        <TopBar
          state={displayedDesktop}
          language={language}
          loading={stateLoading}
          contextPending={contextSwitchPending}
          preview={previewMode}
          hideContent={
            page === "connections" ||
            (page === "settings" && !settingsDiagnosticsOpen)
          }
          onState={receiveState}
          onManageConnections={(profileId) =>
            navigate("connections", { profileId })
          }
          onSelectConnection={(profileId) => {
            void activateConnection(profileId);
          }}
          onSelectScope={selectScope}
          onScopeError={(error) => {
            if (currentState.current?.retryGeneration === undefined)
              setNativeError(error);
          }}
          fallbackFocus={() => heading.current}
          onCreateScope={async (trigger) => {
            if (
              !canCreateSpace ||
              contextSwitchPending ||
              !(await confirmSwitch())
            )
              return;
            scopeReturnFocus.current = trigger;
            setCreateScopeOpen(true);
          }}
          onRenameScope={async (_scope, trigger) => {
            if (
              !canUpdateSpace ||
              !displayedDesktop?.active?.scope ||
              contextSwitchPending ||
              !(await confirmSwitch())
            )
              return;
            scopeReturnFocus.current = trigger;
            setRenameScopeOpen(true);
          }}
        />
        <main id="main">
          <h1 className="sr-only" tabIndex={-1} ref={heading}>
            {t[page]}
          </h1>
          {(contextPending ||
            (quickConnectPending && !quickConnectDialog?.open)) && (
            <PageFeedback kind="loading" title={t.connectionUpdating}>
              <p>{t.connectionUpdatingHint}</p>
            </PageFeedback>
          )}
          {quickConnect.result?.kind === "error" && (
            <PageFeedback
              kind="error"
              title={t.quickConnectFailed}
              action={
                <>
                  <Button
                    variant="outline"
                    disabled={contextSwitchPending}
                    onClick={() => void openQuickConnect()}
                  >
                    {t.retryQuickConnect}
                  </Button>
                  <Button
                    variant="ghost"
                    onClick={() => {
                      heading.current?.focus();
                      setQuickConnect((current) => ({
                        ...current,
                        result: null,
                      }));
                    }}
                  >
                    {t.dismissQuickConnectError}
                  </Button>
                </>
              }
            >
              <p>{connectionError(quickConnect.result.cause, language)}</p>
            </PageFeedback>
          )}
          {stateLoading && (
            <PageFeedback
              kind="loading"
              title={startupRestoring ? t.restoringConnection : t.loadingState}
            />
          )}
          {!stateLoading && stateError != null && (
            <ErrorFeedback
              error={stateError}
              language={language}
              title={t.stateFailed}
              action={
                <Button variant="outline" onClick={() => void loadState()}>
                  {t.retryState}
                </Button>
              }
            />
          )}
          {scopeOutcomeUnknown && (
            <PageFeedback
              kind="warning"
              title={
                language === "zh"
                  ? "空间更改可能已保存。请重新连接原服务，核对空间后再重试。"
                  : "The space change may have been saved. Reconnect to the original service and check the space before retrying."
              }
            />
          )}
          {nativeError != null &&
            !(
              (page === "home" || page === "memories") &&
              !stateLoading &&
              activeCheckFailed
            ) && (
              <ErrorFeedback
                error={nativeError}
                language={language}
                action={
                  <Button
                    variant="outline"
                    onClick={() => navigate("connections")}
                  >
                    {t.manageConnections}
                  </Button>
                }
              />
            )}
          {page === "home" && !stateLoading && activeCheckFailed && active && (
            <ConnectionFailureEmptyState
              serviceName={activeProfile?.name}
              report={active.report}
              language={language}
              busy={contextPending || quickConnectPending}
              onManageConnections={() =>
                void navigate("connections", { profileId: active.connectionId })
              }
              onRetry={() => {
                void activateConnection(active.connectionId);
              }}
            />
          )}
          {localServiceAction && !localServiceDialogOpen && (
            <div className="flex justify-end">
              <Button variant="outline" onClick={() => openLocalService()}>
                {language === "zh"
                  ? "查看本机服务操作"
                  : "View local service operation"}
              </Button>
            </div>
          )}
          {page === "home" &&
            !stateLoading &&
            activeWithoutSpace &&
            !contextPending &&
            !quickConnectPending && (
              <SpaceSelectionEmptyState
                language={language}
                canChooseSpace={canChooseSpace}
                spaceAccessChanged={startupNotice?.kind === "space_changed"}
                onManageConnections={() => void navigate("connections")}
              />
            )}
          {page === "home" &&
            shouldChooseSavedConnection &&
            displayedDesktop && (
              <SavedConnectionEmptyState
                profiles={displayedDesktop.profiles}
                notice={
                  startupNotice && startupNotice.kind !== "space_changed"
                    ? startupNotice
                    : {
                        kind: "confirm",
                        reason: "confirm_saved",
                        preferredProfileId: displayedDesktop.profiles[0]?.id,
                      }
                }
                language={language}
                busy={contextPending || quickConnectPending}
                onManageConnections={(profileId) =>
                  void navigate("connections", { profileId })
                }
                onUseConnection={(profileId) => {
                  void activateConnection(profileId);
                }}
                onRetry={() => void loadState()}
              />
            )}
          {page === "home" &&
            !stateLoading &&
            !shouldChooseSavedConnection &&
            !activeCheckFailed &&
            !activeWithoutSpace && (
              <Overview
                state={displayedDesktop}
                language={language}
                onState={receiveUserState}
                onOpenLocalServer={openLocalSetup}
                onOpenExistingServer={openQuickConnect}
                contextPending={contextSwitchPending}
                preview={previewMode}
              />
            )}
          {page === "home" && !previewMode && (
            <div className="mt-6">
              <DiscoveredAgents
                state={displayedDesktop}
                language={language}
                discovery={discovery}
                stoppedEndpoint={discovery.homeStoppedEndpoint}
              />
            </div>
          )}
          {page === "memories" && (
            <>
              <MemoryWriteRecovery
                submissions={memorySubmissions}
                language={language}
              />
              {!stateLoading && activeCheckFailed && active && (
                <ConnectionFailureEmptyState
                  serviceName={activeProfile?.name}
                  report={active.report}
                  language={language}
                  busy={contextPending || quickConnectPending}
                  onManageConnections={() =>
                    void navigate("connections", {
                      profileId: active.connectionId,
                    })
                  }
                  onRetry={() => {
                    void activateConnection(active.connectionId);
                  }}
                />
              )}
              {!stateLoading &&
                activeWithoutSpace &&
                !contextPending &&
                !quickConnectPending && (
                  <SpaceSelectionEmptyState
                    language={language}
                    canChooseSpace={canChooseSpace}
                    spaceAccessChanged={startupNotice?.kind === "space_changed"}
                    onManageConnections={() => void navigate("connections")}
                  />
                )}
              {shouldChooseSavedConnection && displayedDesktop && (
                <SavedConnectionEmptyState
                  profiles={displayedDesktop.profiles}
                  notice={
                    startupNotice && startupNotice.kind !== "space_changed"
                      ? startupNotice
                      : {
                          kind: "confirm",
                          reason: "confirm_saved",
                          preferredProfileId: displayedDesktop.profiles[0]?.id,
                        }
                  }
                  language={language}
                  busy={contextPending || quickConnectPending}
                  onManageConnections={(profileId) =>
                    void navigate("connections", { profileId })
                  }
                  onUseConnection={(profileId) => {
                    void activateConnection(profileId);
                  }}
                  onRetry={() => void loadState()}
                />
              )}
              {!stateLoading &&
                !shouldChooseSavedConnection &&
                !activeCheckFailed &&
                !activeWithoutSpace && (
                  <MemoryWorkspace
                    key={`memory-${displayedDesktop?.active?.connectionId ?? "none"}`}
                    state={displayedDesktop}
                    language={language}
                    onState={receiveUserState}
                    submissions={memorySubmissions}
                    onDraftChange={updateDirty}
                    onManageConnections={() => navigate("connections")}
                    onOpenLocalServer={openLocalSetup}
                    onOpenExistingServer={openQuickConnect}
                    contextPending={contextSwitchPending}
                    preview={previewMode}
                  />
                )}
            </>
          )}
          {page === "connections" && (
            <ServiceAgentWorkspace
              discovery={previewMode ? undefined : discovery}
              state={displayedDesktop}
              language={language}
              onState={receiveUserState}
              onOpenExistingServer={openQuickConnect}
              activationPending={contextSwitchPending}
              onActivateConnection={(id) => {
                void activateConnection(id).then((activated) => {
                  if (activated) void navigate("home");
                });
              }}
              model={serviceAgentModel}
              startOnLogin={startOnLogin}
              onStartOnLoginChange={(enabled) => {
                setStartOnLogin(enabled);
                globalThis.localStorage?.setItem(
                  "start-on-login",
                  String(enabled),
                );
                if (enabled) {
                  const endedAt = Date.now();
                  setPreviousGuideEndedAt(endedAt);
                  setGuideClock(endedAt);
                  globalThis.localStorage?.setItem(
                    "guide-last-ended-at",
                    String(endedAt),
                  );
                } else {
                  setStartupDisabledByUser(true);
                  globalThis.localStorage?.setItem(
                    "startup-disabled-by-user",
                    "true",
                  );
                  setPreviousGuideEndedAt(null);
                  globalThis.localStorage?.removeItem("guide-last-ended-at");
                }
              }}
              configuredModels={configuredModels}
              onConfiguredModelsChange={setConfiguredModels}
              localModelStatus={previewMode ? null : localModelStatus}
              onLocalModelStatusChange={handleLocalModelStatusChange}
              modelConfigurationRequest={modelConfigurationRequest}
              onModelConfigurationRequestHandled={() =>
                setModelConfigurationRequest(null)
              }
              onDeployLocal={openLocalSetup}
              onServiceOperation={openLocalService}
              localServiceRevision={localServiceRevision}
              onRenameSpace={
                canUpdateSpace && displayedDesktop?.active?.scope
                  ? (trigger) => {
                      if (contextSwitchPending) return;
                      scopeReturnFocus.current = trigger;
                      setRenameScopeOpen(true);
                    }
                  : undefined
              }
              onCreateSpace={
                canCreateSpace
                  ? (trigger) => {
                      if (contextSwitchPending) return;
                      scopeReturnFocus.current = trigger;
                      setCreateScopeOpen(true);
                    }
                  : undefined
              }
              onOpenDiagnostics={() =>
                void navigate("settings", { diagnostics: true })
              }
            />
          )}
          {page === "settings" && (
            <SettingsPage
              endpoint={activeProfile?.endpoint}
              preferences={preferences}
              onPreferenceChange={updatePreference}
              systemNotifications={systemNotifications}
              zoomFailed={zoomFailed}
              preview={previewMode}
              active={displayedDesktop?.active ?? null}
              contextPending={contextSwitchPending}
              diagnosticsOpen={settingsDiagnosticsOpen}
              onDiagnosticsOpenChange={setSettingsDiagnosticsOpen}
              onManageServices={() => void navigate("connections")}
            />
          )}
        </main>
      </div>
      {createScopeOpen && (
        <CreateSpaceDialog
          key={displayedDesktop?.active?.generation}
          pendingCreations={pendingCreations}
          language={language}
          state={displayedDesktop}
          preview={previewMode}
          onClose={() => setCreateScopeOpen(false)}
          onState={receiveSpaceState}
          onCreated={(scope, nextState) => {
            if (nextState) {
              receiveUserState(nextState);
            } else if (previewMode) {
              setPreviewCustomScopes((current) => ({
                ...current,
                [scope.scope_id]: scope,
              }));
              setPreviewScopeId(scope.scope_id);
            } else if (desktop?.active) {
              const generation = desktop.generation + 1;
              receiveUserState({
                ...desktop,
                generation,
                active: { ...desktop.active, generation, scope },
              });
            }
            setCreateScopeOpen(false);
          }}
          returnFocus={() => scopeReturnFocus.current}
        />
      )}
      {renameScopeOpen && displayedDesktop?.active?.scope && (
        <RenameSpaceDialog
          key={renameTarget(
            displayedDesktop,
            displayedDesktop.active.scope.scope_id,
          )}
          language={language}
          state={displayedDesktop}
          scope={displayedDesktop.active.scope}
          preview={previewMode}
          onClose={() => setRenameScopeOpen(false)}
          onState={receiveSpaceState}
          pendingRenames={pendingRenames}
          onUpdated={(scope, nextState) => {
            if (nextState) {
              receiveUserState(nextState);
            } else if (previewMode) {
              setPreviewCustomScopes((current) => ({
                ...current,
                [scope.scope_id]: scope,
              }));
              setPreviewScopeId(scope.scope_id);
            } else if (desktop?.active) {
              const generation = desktop.generation + 1;
              receiveUserState({
                ...desktop,
                generation,
                active: { ...desktop.active, generation, scope },
              });
            }
            setRenameScopeOpen(false);
          }}
          returnFocus={() => scopeReturnFocus.current}
        />
      )}
      {localServiceAction && (
        <LocalServiceDeploymentDialog
          language={language}
          action={localServiceAction}
          open={localServiceDialogOpen}
          preview={previewMode}
          connectionPending={
            !previewMode &&
            (stateLoading || contextPending || quickConnectPending)
          }
          getGeneration={() => currentState.current?.generation}
          captureRestartRecovery={prepareLocalRestartRecovery}
          retainedRestart={retainedLocalRestart}
          connect={connectManagedLocalService}
          onVerified={finishLocalSetup}
          returnFocus={() =>
            localServiceTrigger.current?.isConnected
              ? localServiceTrigger.current
              : heading.current
          }
          onServiceChanged={() =>
            setLocalServiceRevision((current) => current + 1)
          }
          onClose={(pending) => {
            setLocalServiceDialogOpen(false);
            if (!pending) setLocalServiceAction(null);
          }}
          onPreviewComplete={() => {
            receiveUserState(
              previewDesktopState(
                desktop,
                language,
                previewLocalConnectionId,
                previewEmptyScopeId,
              ),
            );
            finishLocalSetup();
          }}
        />
      )}
      {quickConnectDialog && (
        <QuickConnectDialog
          open={quickConnectDialog.open}
          state={displayedDesktop}
          initialProfile={quickConnect.retryProfile}
          language={language}
          onState={(next) => {
            supersedeStartupLoad();
            return receiveState(next, undefined, true);
          }}
          preview={previewMode}
          submitDisabled={contextPending}
          busy={quickConnectPending}
          onStart={startQuickConnect}
          onResult={finishQuickConnect}
          returnFocus={() =>
            quickConnectTrigger.current?.isConnected
              ? quickConnectTrigger.current
              : heading.current
          }
          onClose={closeQuickConnect}
          title={
            quickConnectDialog.fromServices
              ? language === "zh"
                ? "连接已有 PowerContext 服务"
                : "Connect an existing PowerContext service"
              : undefined
          }
        />
      )}
      {quickConnect.result?.kind === "success" && (
        <ActionNotification
          icon={<CircleCheck />}
          title={t.quickConnectSucceeded(quickConnect.result.name)}
          tone="success"
          closeLabel={t.closeNotification}
          onClose={() =>
            setQuickConnect((current) => ({ ...current, result: null }))
          }
        />
      )}
      {startupSuccessVisible ? (
        <StartupSuccessNotification
          language={language}
          onClose={() => setStartupSuccessVisible(false)}
        />
      ) : visibleGuideStep ? (
        <ProgressiveSetupGuide
          step={visibleGuideStep}
          language={language}
          onClose={() => {
            if (visibleGuideStep !== "startup") {
              setDismissedGuideStep(visibleGuideStep);
              return;
            }
            const nextCount = Math.min(2, startupGuideDismissCount + 1);
            const dismissedAt = Date.now();
            setStartupGuideDismissCount(nextCount);
            setStartupGuideDismissedAt(dismissedAt);
            setPreviousGuideEndedAt(dismissedAt);
            setGuideClock(dismissedAt);
            globalThis.localStorage?.setItem(
              "startup-guide-dismiss-count",
              String(nextCount),
            );
            globalThis.localStorage?.setItem(
              "startup-guide-dismissed-at",
              String(dismissedAt),
            );
            globalThis.localStorage?.setItem(
              "guide-last-ended-at",
              String(dismissedAt),
            );
          }}
          onAction={() => {
            setDismissedGuideStep(null);
            if (visibleGuideStep === "startup") {
              const completedAt = Date.now();
              setStartOnLogin(true);
              setPreviousGuideEndedAt(completedAt);
              setGuideClock(completedAt);
              globalThis.localStorage?.setItem("start-on-login", "true");
              globalThis.localStorage?.setItem(
                "guide-last-ended-at",
                String(completedAt),
              );
              globalThis.localStorage?.removeItem(
                "startup-guide-dismiss-count",
              );
              globalThis.localStorage?.removeItem("startup-guide-dismissed-at");
              setStartupSuccessVisible(true);
              return;
            }
            setModelConfigurationRequest("generation");
            void navigate("connections");
          }}
          onSecondaryAction={() => {
            setDismissedGuideStep(null);
            setModelConfigurationRequest("embedding");
            void navigate("connections");
          }}
        />
      ) : null}
      {confirmation}
    </div>
  );
}
