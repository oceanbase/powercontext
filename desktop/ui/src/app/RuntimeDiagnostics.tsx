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
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { ArrowLeft, Copy, RefreshCw, ShieldCheck } from "lucide-react";
import type {
  ActiveView,
  HealthResponse,
  ObservationUnit,
  OpsComponents,
  OpsInspectionReply,
  ReadinessStatus,
  RuntimeCapabilities,
  RuntimeFact,
  SessionSummary,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { opsApi } from "../shared/ops";
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { PageFeedback } from "@/components/ui/feedback";
import { connectionErrorCode } from "./connection-messages";
import { canAttemptOperation } from "./context";
import { diagnosticsMessages, runtimeLabel } from "./diagnostics-messages";
import { ErrorFeedback } from "./ErrorFeedback";
import type { Language } from "./messages";
import { useConfirmation } from "./useConfirmation";

const SUPPORTED_SESSION_SCHEMA_VERSION = 2;

function toUtcDate(value: number | string, seconds: boolean): Date {
  if (typeof value !== "number") return new Date(value);
  return new Date(seconds ? value * 1000 : value);
}

function formatYesNo(
  value: boolean | null | undefined,
  labels: { yes: string; no: string; unknown: string },
): string {
  if (value === null || value === undefined) return labels.unknown;
  return value ? labels.yes : labels.no;
}

function lookupLabel<T extends string>(map: Record<T, string>, key: T): string {
  return Object.hasOwn(map, key) ? map[key] : key;
}

function UtcTimestamp({
  value,
  unknownLabel,
  seconds = false,
}: {
  value: number | string;
  unknownLabel: string;
  seconds?: boolean;
}) {
  const date = toUtcDate(value, seconds);
  if (!Number.isFinite(date.getTime())) return <span>{unknownLabel}</span>;
  const iso = date.toISOString();
  const formatted = `${iso.slice(0, 19).replace("T", " ")} UTC`;
  return (
    <time className="diagnostics-mono" dateTime={iso}>
      {formatted}
    </time>
  );
}

function FactList({ rows }: { rows: Array<[string, ReactNode]> }) {
  return (
    <dl className="diagnostics-facts">
      {rows.map(([label, value]) => (
        <div key={label} className="diagnostics-fact-row">
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function RuntimeErrorFeedback({
  error,
  language,
  kind,
}: {
  error: unknown;
  language: Language;
  kind: "liveness" | "capabilities" | "readiness";
}) {
  const t = diagnosticsMessages[language];
  const code = connectionErrorCode(error);
  if (code === "forbidden" && kind !== "liveness") {
    return (
      <PageFeedback compact kind="error" title={t.observationForbiddenTitle}>
        <p>{t.observationForbiddenBody}</p>
      </PageFeedback>
    );
  }
  if (code === "runtime_not_ready" && kind === "readiness") {
    return (
      <PageFeedback compact kind="error" title={t.readinessUnavailableTitle}>
        <p>{t.readinessUnavailableBody}</p>
      </PageFeedback>
    );
  }
  return <ErrorFeedback language={language} error={error} />;
}

type SampleState<T> =
  | { status: "idle" | "loading" }
  | { status: "done"; sample: RuntimeFact<T> }
  | { status: "error"; error: unknown };

function RuntimeSample<T>({
  state,
  language,
  kind,
  idleText,
  render,
}: {
  state: SampleState<T>;
  language: Language;
  kind: "liveness" | "capabilities" | "readiness";
  idleText?: string;
  render: (value: T) => ReactNode;
}) {
  const t = diagnosticsMessages[language];
  if (state.status === "loading") {
    return <PageFeedback compact kind="loading" title={t.checking} />;
  }
  if (state.status === "error") {
    return (
      <RuntimeErrorFeedback
        error={state.error}
        language={language}
        kind={kind}
      />
    );
  }
  if (state.status !== "done") {
    return idleText ? <p className="diagnostics-muted">{idleText}</p> : null;
  }
  const { sample } = state;
  return (
    <div className="diagnostics-sample">
      <p className="diagnostics-meta">
        <span>{t.checkedAtUtc}:</span>{" "}
        <UtcTimestamp
          value={sample.checkedAt}
          seconds
          unknownLabel={t.unknownTime}
        />
      </p>
      {sample.fact.value !== null && sample.fact.value !== undefined ? (
        render(sample.fact.value)
      ) : (
        <RuntimeErrorFeedback
          error={sample.fact.error}
          language={language}
          kind={kind}
        />
      )}
    </div>
  );
}

function CapabilitiesDetails({
  capabilities,
  language,
}: {
  capabilities: RuntimeCapabilities;
  language: Language;
}) {
  const t = diagnosticsMessages[language];
  const extraction = capabilities.extraction;
  const yesNo = (value?: boolean | null) => formatYesNo(value, t);

  return (
    <div className="diagnostics-stack">
      <FactList
        rows={[
          [t.memoryExtractionAvailable, yesNo(capabilities.memory_extraction)],
          [
            t.handoffGenerationAvailable,
            yesNo(capabilities.handoff_generation),
          ],
          [
            t.searchModes,
            capabilities.search_modes.length > 0
              ? capabilities.search_modes
                  .map((mode) => runtimeLabel(language, mode))
                  .join(" / ")
              : t.noneReported,
          ],
        ]}
      />
      <div className="diagnostics-subsection">
        <h5>{t.extractionHeading}</h5>
        <p className="diagnostics-note">{t.extractionCoverage}</p>
        {extraction ? (
          <>
            <FactList
              rows={[
                [
                  t.extractionConfiguration,
                  runtimeLabel(language, extraction.configuration),
                ],
                [
                  t.backgroundLocation,
                  runtimeLabel(language, extraction.background.location),
                ],
                [
                  t.supervisorState,
                  runtimeLabel(language, extraction.background.state),
                ],
                [
                  t.supervisorRole,
                  extraction.background.role
                    ? runtimeLabel(language, extraction.background.role)
                    : t.notReported,
                ],
                [
                  t.autoScheduling,
                  yesNo(extraction.background.automatic_processing_enabled),
                ],
                [
                  t.observationWindowStart,
                  <UtcTimestamp
                    key="since"
                    value={extraction.observation.since}
                    unknownLabel={t.unknownTime}
                  />,
                ],
                [
                  t.windowCoverage,
                  runtimeLabel(language, extraction.observation.status),
                ],
                [
                  t.lastObservedSuccess,
                  extraction.observation.last_success_at ? (
                    <UtcTimestamp
                      key="success"
                      value={extraction.observation.last_success_at}
                      unknownLabel={t.unknownTime}
                    />
                  ) : (
                    t.noneObserved
                  ),
                ],
                [
                  t.lastHistoricalFailure,
                  extraction.observation.last_failure ? (
                    <span className="diagnostics-inline-group">
                      <UtcTimestamp
                        value={extraction.observation.last_failure.occurred_at}
                        unknownLabel={t.unknownTime}
                      />
                      <span>·</span>
                      <span>
                        {runtimeLabel(
                          language,
                          extraction.observation.last_failure.stage,
                        )}
                      </span>
                      <span>·</span>
                      <span>
                        {runtimeLabel(
                          language,
                          extraction.observation.last_failure.code,
                        )}
                      </span>
                    </span>
                  ) : (
                    t.noneObserved
                  ),
                ],
              ]}
            />
            <p className="diagnostics-footnote">{t.extractionCaveat}</p>
          </>
        ) : (
          <PageFeedback compact kind="empty" title={t.extractionUnavailable} />
        )}
      </div>
    </div>
  );
}

function ConnectedServerSection({
  active,
  contextPending,
  language,
  onManageServices,
}: {
  active: ActiveView | null;
  contextPending: boolean;
  language: Language;
  onManageServices?: () => void;
}) {
  const t = diagnosticsMessages[language];
  const readinessDisclosureId = useId();
  const [liveness, setLiveness] = useState<SampleState<HealthResponse>>({
    status: "idle",
  });
  const [capabilities, setCapabilities] = useState<
    SampleState<RuntimeCapabilities>
  >({ status: "idle" });
  const [readiness, setReadiness] = useState<SampleState<ReadinessStatus>>({
    status: "idle",
  });
  const [running, setRunning] = useState<"observe" | "probe" | undefined>();
  const [cancelling, setCancelling] = useState(false);
  const [cancelled, setCancelled] = useState(false);
  const inFlight = useRef(false);
  const cancelRequested = useRef(false);
  const requestSeq = useRef(0);
  const triggerRef = useRef<HTMLElement | null>(null);
  const refreshButtonRef = useRef<HTMLButtonElement | null>(null);
  const generation = active?.generation;

  const runAction = useCallback(
    async (action: "observe" | "probe", trigger?: HTMLElement | null) => {
      if (generation === undefined || contextPending || inFlight.current) {
        return;
      }
      inFlight.current = true;
      triggerRef.current = trigger ?? null;
      cancelRequested.current = false;
      const request = ++requestSeq.current;
      setRunning(action);
      setCancelled(false);

      async function collect<T>(
        read: () => Promise<RuntimeFact<T>>,
        receive: (next: SampleState<T>) => void,
      ) {
        receive({ status: "loading" });
        try {
          const sample = await read();
          if (request === requestSeq.current && !cancelRequested.current) {
            receive({ status: "done", sample });
          }
        } catch (error) {
          if (request === requestSeq.current && !cancelRequested.current) {
            receive({ status: "error", error });
          }
        }
      }

      try {
        if (action === "observe") {
          await Promise.all([
            collect(
              () => desktopApi.observeRuntimeLiveness(generation),
              setLiveness,
            ),
            collect(
              () => desktopApi.observeRuntimeCapabilities(generation),
              setCapabilities,
            ),
          ]);
        } else {
          await collect(
            () => desktopApi.probeRuntimeReadiness(generation),
            setReadiness,
          );
        }
      } finally {
        if (request === requestSeq.current) {
          inFlight.current = false;
          setRunning(undefined);
          setCancelling(false);
          setCancelled(cancelRequested.current);
          if (cancelRequested.current) {
            setLiveness((state) =>
              state.status === "loading" ? { status: "idle" } : state,
            );
            setCapabilities((state) =>
              state.status === "loading" ? { status: "idle" } : state,
            );
            setReadiness((state) =>
              state.status === "loading" ? { status: "idle" } : state,
            );
          }
        }
      }
    },
    [contextPending, generation],
  );

  // Opening this section reads only passive liveness and capabilities—never readiness.
  useEffect(() => {
    if (generation !== undefined && !contextPending) {
      void runAction("observe");
    }
    return () => {
      requestSeq.current += 1;
      if (generation !== undefined && inFlight.current) {
        inFlight.current = false;
        void desktopApi.cancelRuntime(generation).catch(() => {});
      }
    };
  }, [contextPending, generation, runAction]);

  useLayoutEffect(() => {
    if (cancelled && document.activeElement === document.body) {
      (triggerRef.current ?? refreshButtonRef.current)?.focus();
    }
  }, [cancelled]);

  function cancel() {
    if (
      generation === undefined ||
      !inFlight.current ||
      cancelRequested.current
    ) {
      return;
    }
    cancelRequested.current = true;
    setCancelling(true);
    void desktopApi.cancelRuntime(generation).catch(() => {});
  }

  const readinessQualified = canAttemptOperation(
    active?.report,
    "get_readiness",
  );

  function renderServerBody(): ReactNode {
    if (contextPending) {
      return <PageFeedback compact kind="loading" title={t.contextSwitching} />;
    }
    if (generation === undefined) {
      return (
        <PageFeedback
          compact
          kind="empty"
          title={t.disconnectedTitle}
          action={
            onManageServices ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onManageServices}
              >
                {t.manageServices}
              </Button>
            ) : undefined
          }
        >
          <p>{t.disconnectedBody}</p>
        </PageFeedback>
      );
    }
    return (
      <div className="diagnostics-panel-sections">
        {cancelled && (
          <PageFeedback compact kind="success" title={t.requestCancelled} />
        )}

        <div className="diagnostics-group">
          <h4>{t.livenessHeading}</h4>
          <p className="diagnostics-note">{t.livenessSource}</p>
          <RuntimeSample
            state={liveness}
            language={language}
            kind="liveness"
            render={(value) => {
              const healthy = value.status === "ok";
              return (
                <p className="diagnostics-status-line" role="status">
                  <Badge
                    variant={healthy ? "success" : "secondary"}
                    size="compact"
                  >
                    {healthy
                      ? t.livenessResponded
                      : runtimeLabel(language, value.status)}
                  </Badge>
                </p>
              );
            }}
          />
        </div>

        <div className="diagnostics-group">
          <h4>{t.capabilitiesHeading}</h4>
          <p className="diagnostics-note">{t.capabilitiesSource}</p>
          <RuntimeSample
            state={capabilities}
            language={language}
            kind="capabilities"
            render={(value) => (
              <CapabilitiesDetails capabilities={value} language={language} />
            )}
          />
        </div>

        <div className="diagnostics-group">
          <div className="diagnostics-group-header">
            <div>
              <h4>{t.readinessHeading}</h4>
              <p id={readinessDisclosureId} className="diagnostics-note">
                {t.readinessDisclosure}
              </p>
            </div>
            {readinessQualified && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!!running}
                aria-describedby={readinessDisclosureId}
                onClick={(event) =>
                  void runAction("probe", event.currentTarget)
                }
              >
                <ShieldCheck aria-hidden="true" />
                {running === "probe" ? t.checkingReadiness : t.checkReadiness}
              </Button>
            )}
          </div>
          {!readinessQualified ? (
            <PageFeedback
              compact
              kind="unavailable"
              title={t.readinessUnqualified}
            />
          ) : (
            <RuntimeSample
              state={readiness}
              language={language}
              kind="readiness"
              idleText={t.readinessNotRun}
              render={(value) => (
                <p className="diagnostics-status-line" role="status">
                  <Badge
                    variant={value === "ready" ? "success" : "secondary"}
                    size="compact"
                  >
                    {runtimeLabel(language, value)}
                  </Badge>
                </p>
              )}
            />
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="settings-section">
      <div className="diagnostics-section-header">
        <p className="diagnostics-note">{t.connectedServerIntro}</p>
        {generation !== undefined && !contextPending && (
          <div className="diagnostics-actions">
            <Button
              ref={refreshButtonRef}
              type="button"
              variant="outline"
              size="sm"
              disabled={!!running}
              onClick={(event) =>
                void runAction("observe", event.currentTarget)
              }
            >
              <RefreshCw aria-hidden="true" />
              {running === "observe" ? t.refreshingRuntime : t.refreshRuntime}
            </Button>
            {running && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={cancelling}
                onClick={cancel}
              >
                {cancelling ? t.cancellingRequest : t.cancelRequest}
              </Button>
            )}
          </div>
        )}
      </div>

      <div className="settings-panel diagnostics-panel">
        {renderServerBody()}
      </div>
    </div>
  );
}

function LocalServiceSection({
  language,
  onManageServices,
}: {
  language: Language;
  onManageServices?: () => void;
}) {
  const t = diagnosticsMessages[language];
  const [result, setResult] = useState<{
    reply: OpsInspectionReply;
    checkedAtMs: number;
  } | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const requestSeq = useRef(0);

  const inspect = useCallback(async () => {
    const request = ++requestSeq.current;
    setLoading(true);
    setFailed(false);
    try {
      const reply = await opsApi.inspect();
      if (request !== requestSeq.current) return;
      setResult({ reply, checkedAtMs: Date.now() });
    } catch {
      if (request !== requestSeq.current) return;
      setResult(null);
      setFailed(true);
    } finally {
      if (request === requestSeq.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void inspect();
    return () => {
      requestSeq.current += 1;
    };
  }, [inspect]);

  const componentFields: Array<[keyof OpsComponents, string]> = [
    ["support", t.localPlatformSupport],
    ["registration", t.localRegistration],
    ["definition", t.localDefinition],
    ["managerOwnership", t.localOwnership],
    ["manager", t.localManagerState],
    ["liveness", t.localLiveness],
    ["resources", t.localResources],
    ["configuration", t.localConfiguration],
    ["maintenance", t.localMaintenance],
    ["installationStage", t.localInstallationStage],
  ];

  const components = result?.reply.components;
  const incomplete =
    failed ||
    (result !== null && (result.reply.outcome !== "succeeded" || !components));

  return (
    <div className="settings-section">
      <div className="diagnostics-section-header">
        <p className="diagnostics-note">{t.localServiceSource}</p>
        <div className="diagnostics-actions">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={loading}
            onClick={() => void inspect()}
          >
            <RefreshCw aria-hidden="true" />
            {t.refreshLocalFacts}
          </Button>
          {onManageServices && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onManageServices}
            >
              {t.manageServices}
            </Button>
          )}
        </div>
      </div>

      <div className="settings-panel diagnostics-panel">
        {loading ? (
          <PageFeedback compact kind="loading" title={t.inspectingLocal} />
        ) : (
          <div className="diagnostics-stack">
            {result && (
              <p className="diagnostics-meta">
                <span>{t.checkedAtUtc}:</span>{" "}
                <UtcTimestamp
                  value={result.checkedAtMs}
                  unknownLabel={t.unknownTime}
                />
              </p>
            )}
            {components && (
              <FactList
                rows={componentFields.map(([field, label]) => [
                  label,
                  runtimeLabel(language, components[field]),
                ])}
              />
            )}
            {incomplete && (
              <PageFeedback
                compact
                kind="unavailable"
                title={t.localUnavailableTitle}
                action={
                  onManageServices ? (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={onManageServices}
                    >
                      {t.manageServices}
                    </Button>
                  ) : undefined
                }
              >
                <p>{t.localUnavailableBody}</p>
              </PageFeedback>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function SessionOperationTable({
  unit,
  summary,
  language,
  formatter,
}: {
  unit: ObservationUnit;
  summary: SessionSummary;
  language: Language;
  formatter: Intl.NumberFormat;
}) {
  const t = diagnosticsMessages[language];
  const groups = summary.operations.filter((group) => group.unit === unit);
  const title = unit === "http_request" ? t.httpRequests : t.userOperations;
  const hint = unit === "http_request" ? t.httpHint : t.userOperationsHint;

  return (
    <div className="diagnostics-subsection">
      <h4>{title}</h4>
      <p className="diagnostics-note">{hint}</p>
      {groups.length === 0 ? (
        <p className="diagnostics-muted">{t.noSamples}</p>
      ) : (
        <div
          className="diagnostics-table-region"
          role="region"
          aria-label={title}
          tabIndex={0}
        >
          <table className="diagnostics-table">
            <caption className="sr-only">{title}</caption>
            <thead>
              <tr>
                <th scope="col">{t.colOperation}</th>
                <th scope="col">{t.colSamples}</th>
                <th scope="col">{t.colSuccess}</th>
                <th scope="col">{t.colFailure}</th>
                <th scope="col">{t.colCancelled}</th>
                <th scope="col">{t.colUnknown}</th>
                <th scope="col">{t.colMinMs}</th>
                <th scope="col">{t.colMeanMs}</th>
                <th scope="col">{t.colMaxMs}</th>
              </tr>
            </thead>
            <tbody>
              {groups.map((group) => (
                <tr key={group.operation}>
                  <th scope="row">
                    <span>{lookupLabel(t.operations, group.operation)}</span>
                    <code className="diagnostics-code-sub">
                      {group.operation}
                    </code>
                  </th>
                  <td className="diagnostics-num">
                    {formatter.format(group.sampleCount)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.outcomes.success)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.outcomes.failure)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.outcomes.cancelled)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.outcomes.unknown)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.minDurationMs)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.meanDurationMs)}
                  </td>
                  <td className="diagnostics-num">
                    {formatter.format(group.maxDurationMs)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function DiagnosticPreviewDialog({
  language,
  returnFocus,
  onClose,
}: {
  language: Language;
  returnFocus: () => HTMLElement | null;
  onClose: () => void;
}) {
  const t = diagnosticsMessages[language];
  const descriptionId = useId();
  const [text, setText] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [copying, setCopying] = useState(false);
  const [copied, setCopied] = useState<boolean | null>(null);
  const loadSeq = useRef(0);
  const copySeq = useRef(0);

  const load = useCallback(async () => {
    const request = ++loadSeq.current;
    copySeq.current += 1;
    setText(null);
    setFailed(false);
    setCopying(false);
    setCopied(null);
    try {
      const value = await desktopApi.previewSessionDiagnostics();
      if (request !== loadSeq.current) return;
      if (value.length === 0) setFailed(true);
      else setText(value);
    } catch {
      if (request === loadSeq.current) setFailed(true);
    }
  }, []);

  useEffect(() => {
    void load();
    return () => {
      loadSeq.current += 1;
      copySeq.current += 1;
    };
  }, [load]);

  async function copy() {
    if (text === null || copying) return;
    const request = ++copySeq.current;
    setCopying(true);
    setCopied(null);
    try {
      await navigator.clipboard.writeText(text);
      if (request === copySeq.current) setCopied(true);
    } catch {
      if (request === copySeq.current) setCopied(false);
    } finally {
      if (request === copySeq.current) setCopying(false);
    }
  }

  function renderPreviewBody(): ReactNode {
    if (failed) {
      return (
        <PageFeedback
          compact
          kind="error"
          title={t.previewFailed}
          action={
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void load()}
            >
              {t.previewRetry}
            </Button>
          }
        />
      );
    }
    if (text === null) {
      return <PageFeedback compact kind="loading" title={t.previewLoading} />;
    }
    return (
      <>
        <textarea
          className="diagnostics-preview-text"
          aria-label={t.previewTextLabel}
          readOnly
          value={text}
          rows={12}
          onFocus={(event) => event.currentTarget.select()}
        />
        {copied !== null && (
          <PageFeedback
            compact
            kind={copied ? "success" : "error"}
            title={copied ? t.copied : t.copyFailed}
          />
        )}
      </>
    );
  }

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        className="diagnostics-preview-dialog"
        aria-describedby={descriptionId}
        returnFocus={returnFocus}
      >
        <DialogHeader>
          <DialogTitle>{t.previewTitle}</DialogTitle>
          <DialogCloseButton label={t.closePreview} />
        </DialogHeader>
        <DialogBody>
          <DialogDescription id={descriptionId}>
            {t.previewHint}
          </DialogDescription>
          {renderPreviewBody()}
        </DialogBody>
        <DialogFooter>
          <Button type="button" variant="outline" size="sm" onClick={onClose}>
            {t.closePreview}
          </Button>
          {text !== null && (
            <Button
              type="button"
              size="sm"
              disabled={copying}
              onClick={() => void copy()}
            >
              <Copy aria-hidden="true" />
              {copying ? t.copying : t.copyDiagnostics}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function SessionDiagnosticsSection({ language }: { language: Language }) {
  const t = diagnosticsMessages[language];
  const [summary, setSummary] = useState<SessionSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [resetResult, setResetResult] = useState<boolean | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const requestSeq = useRef(0);
  const previewTriggerRef = useRef<HTMLButtonElement | null>(null);
  const { confirm, confirmation } = useConfirmation(language);

  const load = useCallback(async () => {
    const request = ++requestSeq.current;
    setLoading(true);
    setFailed(false);
    try {
      const next = await desktopApi.sessionSummary();
      if (request === requestSeq.current) setSummary(next);
    } catch {
      if (request === requestSeq.current) {
        setSummary(null);
        setFailed(true);
      }
    } finally {
      if (request === requestSeq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    return () => {
      requestSeq.current += 1;
    };
  }, [load]);

  async function reset() {
    if (loading || resetting) return;
    const confirmed = await confirm({
      title: t.resetConfirmTitle,
      message: t.resetConfirmMessage,
      confirmLabel: t.resetConfirmAction,
      destructive: true,
    });
    if (!confirmed) return;
    const request = ++requestSeq.current;
    setResetting(true);
    setResetResult(null);
    try {
      await desktopApi.resetSessionObservations();
      if (request !== requestSeq.current) return;
      setResetResult(true);
      setResetting(false);
      await load();
    } catch {
      if (request === requestSeq.current) {
        setResetResult(false);
        setResetting(false);
      }
    }
  }

  const supported = summary?.schemaVersion === SUPPORTED_SESSION_SCHEMA_VERSION;
  const formatter = useMemo(
    () => new Intl.NumberFormat(language, { maximumFractionDigits: 1 }),
    [language],
  );

  const httpTotal =
    supported && summary
      ? summary.operations
          .filter((group) => group.unit === "http_request")
          .reduce((sum, group) => sum + group.sampleCount, 0)
      : 0;
  const actionTotal =
    supported && summary
      ? summary.operations
          .filter((group) => group.unit === "user_operation")
          .reduce((sum, group) => sum + group.sampleCount, 0)
      : 0;

  function renderSessionBody(): ReactNode {
    if (loading) {
      return <PageFeedback compact kind="loading" title={t.sessionLoading} />;
    }
    if (failed) {
      return (
        <PageFeedback
          compact
          kind="error"
          title={t.sessionReadFailed}
          action={
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={resetting}
              onClick={() => void load()}
            >
              {t.sessionRetry}
            </Button>
          }
        >
          <p>{t.sessionRetryHint}</p>
        </PageFeedback>
      );
    }
    if (summary && !supported) {
      return (
        <PageFeedback compact kind="unavailable" title={t.sessionUnsupported}>
          <p>{t.sessionUnsupportedHint}</p>
        </PageFeedback>
      );
    }
    if (!summary) return null;
    return (
      <>
        <div className="diagnostics-group">
          <dl className="diagnostics-totals">
            <div>
              <dt>{t.httpRequests}</dt>
              <dd className="diagnostics-num">{formatter.format(httpTotal)}</dd>
            </div>
            <div>
              <dt>{t.userOperations}</dt>
              <dd className="diagnostics-num">
                {formatter.format(actionTotal)}
              </dd>
            </div>
          </dl>
        </div>

        <div className="diagnostics-group">
          <h4>{t.coverageHeading}</h4>
          <FactList
            rows={[
              [
                t.sessionStart,
                <UtcTimestamp
                  key="sessionStart"
                  value={summary.sessionStartedAtMs}
                  unknownLabel={t.unknownTime}
                />,
              ],
              [
                t.windowStart,
                <UtcTimestamp
                  key="windowStart"
                  value={summary.windowStartedAtMs}
                  unknownLabel={t.unknownTime}
                />,
              ],
              [
                t.snapshotAt,
                <UtcTimestamp
                  key="generatedAt"
                  value={summary.generatedAtMs}
                  unknownLabel={t.unknownTime}
                />,
              ],
              [
                t.retained,
                <span key="retained" className="diagnostics-num">
                  {formatter.format(summary.recent.length)}
                </span>,
              ],
              [
                t.capacity,
                <span key="capacity" className="diagnostics-num">
                  {formatter.format(summary.capacity)}
                </span>,
              ],
              [
                t.evicted,
                <span key="evicted" className="diagnostics-num">
                  {formatter.format(summary.evicted)}
                </span>,
              ],
              [
                t.dropped,
                <span key="dropped" className="diagnostics-num">
                  {formatter.format(summary.droppedSinceStart)}
                </span>,
              ],
            ]}
          />
          <p className="diagnostics-footnote">{t.bounds}</p>
          {(summary.evicted > 0 || summary.droppedSinceStart > 0) && (
            <PageFeedback compact kind="warning" title={t.incomplete}>
              <p>{t.incompleteHint}</p>
            </PageFeedback>
          )}
          <details className="diagnostics-details">
            <summary>{t.includedOperations}</summary>
            <div className="diagnostics-coverage-lists">
              <div>
                <h5>{t.httpRequests}</h5>
                <ul>
                  {summary.coverage.httpOperations.map((operation) => (
                    <li key={operation}>
                      {lookupLabel(t.operations, operation)}
                    </li>
                  ))}
                </ul>
              </div>
              <div>
                <h5>{t.userOperations}</h5>
                <ul>
                  {summary.coverage.userOperations.map((operation) => (
                    <li key={operation}>
                      {lookupLabel(t.operations, operation)}
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          </details>
        </div>

        <div className="diagnostics-group">
          {summary.recent.length === 0 && (
            <PageFeedback compact kind="empty" title={t.sessionEmpty}>
              <p>{t.sessionEmptyHint}</p>
            </PageFeedback>
          )}
          <p className="diagnostics-note">{t.outcomesHint}</p>
          <p className="diagnostics-note">{t.timingHint}</p>
          <p className="diagnostics-footnote">{t.scrollHint}</p>
          <SessionOperationTable
            unit="http_request"
            summary={summary}
            language={language}
            formatter={formatter}
          />
          <SessionOperationTable
            unit="user_operation"
            summary={summary}
            language={language}
            formatter={formatter}
          />
        </div>

        <div className="diagnostics-group">
          <h4>{t.localOpsHeading}</h4>
          {!summary.coverage.installerOps ? (
            <p className="diagnostics-muted">{t.localOpsUnavailable}</p>
          ) : (
            <div className="diagnostics-stack">
              <p className="diagnostics-note">{t.localOpsHint}</p>
              <p className="diagnostics-footnote">{t.opsReferenceHint}</p>
              <FactList
                rows={[
                  [
                    t.opsRetained,
                    <span key="opsRetained" className="diagnostics-num">
                      {formatter.format(summary.installerOps.recent.length)}
                    </span>,
                  ],
                  [
                    t.opsCapacity,
                    <span key="opsCapacity" className="diagnostics-num">
                      {formatter.format(summary.installerOps.capacity)}
                    </span>,
                  ],
                  [
                    t.evicted,
                    <span key="opsEvicted" className="diagnostics-num">
                      {formatter.format(summary.installerOps.evicted)}
                    </span>,
                  ],
                  [
                    t.dropped,
                    <span key="opsDropped" className="diagnostics-num">
                      {formatter.format(summary.installerOps.droppedSinceStart)}
                    </span>,
                  ],
                ]}
              />
              {(summary.installerOps.evicted > 0 ||
                summary.installerOps.droppedSinceStart > 0) && (
                <PageFeedback compact kind="warning" title={t.opsIncomplete} />
              )}
              {summary.installerOps.recent.length === 0 ? (
                <p className="diagnostics-muted">{t.opsEmpty}</p>
              ) : (
                <div
                  className="diagnostics-table-region"
                  role="region"
                  aria-label={t.localOpsHeading}
                  tabIndex={0}
                >
                  <table className="diagnostics-table">
                    <caption className="sr-only">{t.localOpsHeading}</caption>
                    <thead>
                      <tr>
                        <th scope="col">{t.opsReference}</th>
                        <th scope="col">{t.opsAction}</th>
                        <th scope="col">{t.opsAttempt}</th>
                        <th scope="col">{t.opsPhase}</th>
                        <th scope="col">{t.opsAttemptPhase}</th>
                        <th scope="col">{t.opsOutcome}</th>
                        <th scope="col">{t.opsError}</th>
                        <th scope="col">{t.opsObservedAt}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {summary.installerOps.recent.map((record, index) => (
                        <tr key={`${record.operationId}-${index}`}>
                          <th scope="row">
                            <code className="diagnostics-mono">
                              {record.operationId}
                            </code>
                          </th>
                          <td>{lookupLabel(t.opsActions, record.action)}</td>
                          <td className="diagnostics-num">
                            {record.attempt ?? t.notObserved}
                          </td>
                          <td>
                            {record.phase
                              ? lookupLabel(t.opsPhases, record.phase)
                              : t.notObserved}
                          </td>
                          <td>
                            {record.attemptPhase
                              ? lookupLabel(
                                  t.opsAttemptPhases,
                                  record.attemptPhase,
                                )
                              : t.notObserved}
                          </td>
                          <td>{lookupLabel(t.opsOutcomes, record.outcome)}</td>
                          <td>
                            {record.errorCode || record.bridgeError ? (
                              <span className="diagnostics-inline-group">
                                {record.errorCode && (
                                  <code className="diagnostics-mono">
                                    {record.errorCode}
                                  </code>
                                )}
                                {record.bridgeError && (
                                  <code className="diagnostics-mono">
                                    {record.bridgeError}
                                  </code>
                                )}
                              </span>
                            ) : (
                              t.notObserved
                            )}
                          </td>
                          <td>
                            <UtcTimestamp
                              value={record.observedAtMs}
                              unknownLabel={t.unknownTime}
                            />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </div>
      </>
    );
  }

  return (
    <div className="settings-section">
      <div className="diagnostics-section-header">
        <p className="diagnostics-note">{t.sessionScope}</p>
        <div className="diagnostics-actions">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={loading || resetting}
            onClick={() => {
              setResetResult(null);
              void load();
            }}
          >
            <RefreshCw aria-hidden="true" />
            {t.refreshSession}
          </Button>
          <Button
            ref={previewTriggerRef}
            type="button"
            variant="outline"
            size="sm"
            disabled={!supported || loading || resetting}
            onClick={() => setPreviewOpen(true)}
          >
            {t.previewDiagnostics}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={loading || resetting || (summary !== null && !supported)}
            onClick={() => void reset()}
          >
            {t.resetSession}
          </Button>
        </div>
      </div>

      <div className="settings-panel diagnostics-panel">
        <div className="diagnostics-panel-sections">
          {resetting && (
            <PageFeedback compact kind="loading" title={t.resettingSession} />
          )}
          {resetResult !== null && (
            <PageFeedback
              compact
              kind={resetResult ? "success" : "error"}
              title={resetResult ? t.resetDone : t.resetFailed}
            />
          )}
          {renderSessionBody()}
        </div>
      </div>

      {previewOpen && (
        <DiagnosticPreviewDialog
          language={language}
          returnFocus={() => previewTriggerRef.current}
          onClose={() => setPreviewOpen(false)}
        />
      )}
      {confirmation}
    </div>
  );
}

export function RuntimeDiagnostics({
  active,
  contextPending = false,
  language,
  preview = false,
  onBack,
  onManageServices,
}: {
  active: ActiveView | null;
  contextPending?: boolean;
  language: Language;
  preview?: boolean;
  onBack?: () => void;
  onManageServices?: () => void;
}) {
  const t = diagnosticsMessages[language];
  const headingRef = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    headingRef.current?.focus();
  }, []);

  const contextKey = `${active?.generation ?? "none"}-${active?.connectionId ?? "none"}-${active?.scope?.scope_id ?? "none"}-${contextPending}`;

  return (
    <div className="settings-page diagnostics-page">
      <header className="diagnostics-header">
        {onBack && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="diagnostics-back-button"
            onClick={onBack}
          >
            <ArrowLeft aria-hidden="true" />
            {t.backToSettings}
          </Button>
        )}
        <h2 ref={headingRef} tabIndex={-1}>
          {t.pageTitle}
        </h2>
      </header>

      {preview ? (
        <PageFeedback kind="unavailable" title={t.previewUnavailableTitle}>
          <p>{t.previewUnavailableBody}</p>
        </PageFeedback>
      ) : (
        <Accordion type="single" collapsible>
          <AccordionItem value="server">
            <AccordionTrigger className="gap-2 py-3 font-medium">
              {t.connectedServerHeading}
            </AccordionTrigger>
            <AccordionContent>
              <ConnectedServerSection
                key={`server-${contextKey}`}
                active={active}
                contextPending={contextPending}
                language={language}
                onManageServices={onManageServices}
              />
            </AccordionContent>
          </AccordionItem>
          <AccordionItem value="local">
            <AccordionTrigger className="gap-2 py-3 font-medium">
              {t.localServiceHeading}
            </AccordionTrigger>
            <AccordionContent>
              <LocalServiceSection
                language={language}
                onManageServices={onManageServices}
              />
            </AccordionContent>
          </AccordionItem>
          <AccordionItem value="session">
            <AccordionTrigger className="gap-2 py-3 font-medium">
              {t.sessionHeading}
            </AccordionTrigger>
            <AccordionContent>
              <SessionDiagnosticsSection
                key={`session-${contextKey}`}
                language={language}
              />
            </AccordionContent>
          </AccordionItem>
        </Accordion>
      )}
    </div>
  );
}
