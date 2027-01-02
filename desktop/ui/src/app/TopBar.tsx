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

import { useEffect, useId, useRef, useState } from "react";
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
import { Field, FieldError, FieldLabel } from "@/components/ui/field";
import { Input, InputIcon } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Check, ChevronsUpDown, Pencil, Plus, Search } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type {
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionError, connectionErrorCode } from "./connection-messages";
import {
  activeCheckReport,
  connectionCheckReport,
  connectionVerified,
  canAttemptOperation,
  refreshConnectionState,
} from "./context";
import { messages, type Language } from "./messages";
import { previewScopes } from "./preview-data";

type Props = {
  state: DesktopState | null;
  language: Language;
  loading?: boolean;
  contextPending?: boolean;
  preview?: boolean;
  onManageConnections: (profileId?: string) => void;
  onState?: (state: DesktopState) => void;
  onSelectConnection?: (profileId: string) => void;
  onSelectScope?: (generation: number, scopeId: string) => Promise<void>;
  onScopeError?: (error: unknown) => void;
  fallbackFocus?: () => HTMLElement | null;
  onCreateScope?: (trigger: HTMLElement) => void;
  onRenameScope?: (scope: ScopeDescriptor, trigger: HTMLElement) => void;
  onOpenScopes?: (trigger: HTMLElement) => void;
  /** Kept optional for callers while the disconnect action is retired. */
  onDisconnect?: () => void;
  hideContent?: boolean;
};

export function TopBar({
  state,
  language,
  loading = false,
  contextPending = false,
  preview = false,
  onManageConnections,
  onState,
  onSelectConnection,
  onSelectScope,
  onScopeError,
  fallbackFocus,
  onCreateScope,
  onRenameScope,
  hideContent = false,
}: Props) {
  const t = messages[language];
  const [open, setOpen] = useState<"connection" | "scope" | null>(null);
  const [exactScopeGeneration, setExactScopeGeneration] = useState<
    number | null
  >(null);
  const wrap = useRef<HTMLDivElement>(null);
  const scopeTrigger = useRef<HTMLButtonElement>(null);
  const openingScopeDialog = useRef(false);
  const active = state?.active;
  const activeProfile = state?.profiles.find(
    (profile) => profile.id === active?.connectionId,
  );
  const hasService = !!activeProfile;
  const canListSpaces =
    preview || canAttemptOperation(active?.report, "list_scopes");
  const canCreateSpace =
    preview || canAttemptOperation(active?.report, "create_scope");
  const canUpdateSpace =
    preview || canAttemptOperation(active?.report, "update_scope");
  const canSelectById =
    !preview &&
    !!onSelectScope &&
    canAttemptOperation(active?.report, "get_scope");
  const hasScopeMenu =
    hasService &&
    (!!active?.scope ||
      canSelectById ||
      canCreateSpace ||
      (preview && canListSpaces));
  const scopeTitle =
    active?.scope?.title ??
    (language === "zh" ? "选择记忆空间" : "Select a memory space");
  const activeReport = activeCheckReport(state);
  const serviceUnavailable =
    !!activeReport &&
    !!(
      activeReport.liveness.error ||
      activeReport.readiness.error ||
      (activeReport.readiness.value &&
        activeReport.readiness.value.status !== "ready")
    );
  const serviceStatus = loading
    ? "checking"
    : serviceUnavailable
      ? "unavailable"
      : connectionVerified(activeReport)
        ? "ready"
        : "unknown";
  const serviceStatusLabel =
    language === "zh"
      ? {
          checking: "正在检查",
          ready: "连接可用",
          unavailable: "服务异常",
          unknown: "状态未知",
        }[serviceStatus]
      : {
          checking: "Checking",
          ready: "Connection available",
          unavailable: "Service unavailable",
          unknown: "Status unknown",
        }[serviceStatus];

  useEffect(() => {
    if (hideContent || !hasService) setOpen(null);
  }, [hasService, hideContent]);

  useEffect(() => {
    const element = wrap.current;
    if (!element) return;
    const update = () =>
      document.documentElement.style.setProperty(
        "--topbar-height",
        `${element.getBoundingClientRect().height}px`,
      );
    update();
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    observer?.observe(element);
    return () => {
      observer?.disconnect();
      document.documentElement.style.removeProperty("--topbar-height");
    };
  }, []);

  return (
    <div className="topbar" ref={wrap}>
      {hasService && !hideContent && (
        <div className="context-switchers" aria-label={t.globalContext}>
          <DropdownMenu
            open={open === "connection"}
            onOpenChange={(nextOpen) => setOpen(nextOpen ? "connection" : null)}
          >
            <DropdownMenuTrigger asChild>
              <Button
                variant="context"
                size="sm"
                className="context-switcher service-switcher"
                disabled={contextPending}
                aria-label={`${language === "zh" ? "当前服务" : "Current service"}: ${activeProfile.name}, ${serviceStatusLabel}`}
              >
                <span className="context-switcher-label">
                  {activeProfile.name}
                </span>
                <span
                  className={`service-status-dot${serviceStatus === "ready" ? " service-status-dot-success" : serviceStatus === "unavailable" ? " service-status-dot-danger" : ""}`}
                  aria-hidden="true"
                />
                <ChevronsUpDown
                  className="context-swap-icon"
                  aria-hidden="true"
                />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="start"
              aria-label={t.manageConnections}
              className="context-menu min-w-[260px] max-w-[360px]"
            >
              <ConnectionMenu
                state={state}
                activeId={active?.connectionId}
                label={t.manageConnections}
                activeLabel={language === "zh" ? "当前" : "Active"}
                language={language}
                onSelectConnection={(profileId) => {
                  if (onSelectConnection) onSelectConnection(profileId);
                  else onManageConnections(profileId);
                }}
                onManageConnections={onManageConnections}
              />
            </DropdownMenuContent>
          </DropdownMenu>
          {hasScopeMenu && active && (
            <>
              <span className="context-separator" aria-hidden="true">
                /
              </span>
              <DropdownMenu
                open={open === "scope"}
                onOpenChange={(nextOpen) => setOpen(nextOpen ? "scope" : null)}
              >
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="context"
                    size="sm"
                    ref={scopeTrigger}
                    className="context-switcher scope-switcher"
                    disabled={contextPending}
                    aria-label={
                      active.scope
                        ? `${language === "zh" ? "当前记忆空间" : "Current memory space"}: ${scopeTitle}`
                        : scopeTitle
                    }
                  >
                    <span className="context-switcher-label">{scopeTitle}</span>
                    <ChevronsUpDown
                      className="context-swap-icon"
                      aria-hidden="true"
                    />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent
                  align="start"
                  className="context-menu flex max-w-[360px] min-w-[260px] flex-col"
                  onCloseAutoFocus={(event) => {
                    if (openingScopeDialog.current) {
                      event.preventDefault();
                      openingScopeDialog.current = false;
                    }
                  }}
                >
                  <ScopeMenu
                    key={JSON.stringify([
                      active.connectionId,
                      active.generation,
                    ])}
                    active={active.scope}
                    generation={active.generation}
                    list={canListSpaces && open === "scope"}
                    canCreate={canCreateSpace && !!onCreateScope}
                    canRename={canUpdateSpace && !!onRenameScope}
                    preview={preview}
                    language={language}
                    onState={onState}
                    onSelect={(scopeId) => {
                      if (scopeId === active.scope?.scope_id) return;
                      void onSelectScope?.(active.generation, scopeId).catch(
                        (error) => onScopeError?.(error),
                      );
                    }}
                    onSelectById={
                      canSelectById
                        ? () => {
                            openingScopeDialog.current = true;
                            setExactScopeGeneration(active.generation);
                          }
                        : undefined
                    }
                    onCreate={() => {
                      const trigger = scopeTrigger.current;
                      if (trigger && onCreateScope) {
                        openingScopeDialog.current = true;
                        onCreateScope(trigger);
                      }
                    }}
                    onRename={(scope) => {
                      const trigger = scopeTrigger.current;
                      if (trigger && onRenameScope) {
                        openingScopeDialog.current = true;
                        onRenameScope(scope, trigger);
                      }
                    }}
                  />
                </DropdownMenuContent>
              </DropdownMenu>
            </>
          )}
        </div>
      )}
      {exactScopeGeneration !== null && onSelectScope && (
        <ExactScopeDialog
          language={language}
          current={
            !hideContent &&
            canSelectById &&
            active?.generation === exactScopeGeneration
          }
          pending={contextPending}
          onSelect={(id) => onSelectScope(exactScopeGeneration, id)}
          onDismiss={() => setExactScopeGeneration(null)}
          returnFocus={() =>
            scopeTrigger.current && !scopeTrigger.current.disabled
              ? scopeTrigger.current
              : (fallbackFocus?.() ?? null)
          }
        />
      )}
      <span
        className="topbar-spacer"
        data-tauri-drag-region
        aria-hidden="true"
      />
    </div>
  );
}

function ConnectionMenu({
  state,
  activeId,
  label,
  activeLabel,
  language,
  onSelectConnection,
  onManageConnections,
}: {
  state: DesktopState | null;
  activeId?: string;
  label: string;
  activeLabel: string;
  language: Language;
  onSelectConnection: (profileId: string) => void;
  onManageConnections: (profileId?: string) => void;
}) {
  return (
    <>
      {state?.profiles.map((profile) => {
        const report = connectionCheckReport(state, profile.id);
        const unavailable = !!(
          report?.liveness.error ||
          report?.readiness.error ||
          (report?.readiness.value && report.readiness.value.status !== "ready")
        );
        const status = unavailable
          ? "unavailable"
          : connectionVerified(report)
            ? "ready"
            : "unknown";
        const statusLabel =
          language === "zh"
            ? {
                ready: "服务正常",
                unavailable: "服务异常",
                unknown: "状态未知",
              }[status]
            : {
                ready: "Service ready",
                unavailable: "Service unavailable",
                unknown: "Status unknown",
              }[status];
        return (
          <DropdownMenuItem
            key={profile.id}
            className="menu-item"
            onSelect={() => onSelectConnection(profile.id)}
          >
            <span className="context-menu-option">
              <span className="context-menu-option-title">
                <span>{profile.name}</span>
                <span
                  className={`service-status-dot${status === "ready" ? " service-status-dot-success" : status === "unavailable" ? " service-status-dot-danger" : ""}`}
                  role="img"
                  aria-label={statusLabel}
                />
              </span>
              {profile.id === activeId && <Check aria-label={activeLabel} />}
            </span>
            <span className="meta">{profile.endpoint}</span>
          </DropdownMenuItem>
        );
      })}
      <DropdownMenuSeparator className="menu-separator" />
      <DropdownMenuItem
        className="menu-item"
        onSelect={() => onManageConnections()}
      >
        {label}
      </DropdownMenuItem>
    </>
  );
}

function appendScopes(
  previous: ScopeDescriptor[],
  next: ScopeDescriptor[],
): ScopeDescriptor[] {
  const seen = new Set(previous.map((scope) => scope.scope_id));
  const items = [...previous];
  for (const scope of next) {
    if (seen.has(scope.scope_id)) continue;
    seen.add(scope.scope_id);
    items.push(scope);
  }
  return items;
}

function ScopeMenu({
  active,
  generation,
  list,
  canCreate,
  canRename,
  preview,
  language,
  onState,
  onSelect,
  onSelectById,
  onCreate,
  onRename,
}: {
  active: ScopeDescriptor | null;
  generation: number;
  list: boolean;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  onState?: (state: DesktopState) => void;
  onSelect: (scopeId: string) => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
}) {
  const t = messages[language];
  const input = useRef<HTMLInputElement>(null);
  const movingFrom = useRef<HTMLElement | null>(null);
  const [title, setTitle] = useState("");
  const query = title.trim();
  const [request, setRequest] = useState<{ cursor: string | null }>();
  const [paginationPending, setPaginationPending] = useState(false);
  const [page, setPage] = useState<ScopePage>();
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    if (!list || preview) return;
    let current = true;
    const cursor = request?.cursor ?? null;
    setError(null);
    const load = () => {
      void desktopApi.scopes(generation, query, cursor).then(
        (next) => {
          if (!current) return;
          setPage((previous) => ({
            ...next,
            items: appendScopes(
              cursor && previous ? previous.items : [],
              next.items,
            ),
          }));
          setPaginationPending(false);
        },
        (reason: unknown) => {
          if (!current) return;
          setError(reason);
          setPaginationPending(false);
          if (onState)
            void refreshConnectionState((next) => {
              if (current) onState(next);
            });
        },
      );
    };
    // Debounce typing only. Opening, clearing, paging and retrying are immediate.
    const timer = query && !request ? window.setTimeout(load, 200) : undefined;
    if (timer === undefined) load();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [request, query, generation, list, onState, preview]);

  const code = connectionErrorCode(error);
  const denied = code === "forbidden" || code === "unauthorized";
  const nextCursor = denied ? null : page?.next_cursor;
  const restart =
    !denied &&
    (code === "cursor_expired" ||
      (!request?.cursor && (paginationPending || error != null)));
  const scopes = preview
    ? previewScopes(language).filter((scope) =>
        scope.title.toLowerCase().includes(query.toLowerCase()),
      )
    : list && !denied
      ? (page?.items ?? [])
      : [];
  let choices = scopes;
  if (active && !query) {
    choices = scopes.some((scope) => scope.scope_id === active.scope_id)
      ? scopes.map((scope) =>
          scope.scope_id === active.scope_id ? active : scope,
        )
      : [active, ...scopes];
  }
  const titles = new Set<string>();
  const duplicates = new Set<string>();
  for (const scope of choices) {
    if (titles.has(scope.title)) duplicates.add(scope.title);
    titles.add(scope.title);
  }
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;
  // Keep exact-ID access first when the service has no usable list yet.
  const exactFirst = !active && !page && !query && !preview;
  const exact = onSelectById && (
    <DropdownMenuItem className="menu-item" onSelect={onSelectById}>
      {t.selectScopeById}
    </DropdownMenuItem>
  );

  return (
    <>
      {exactFirst && exact}
      {list && !denied && !exactFirst && (
        <div className="shrink-0 border-b border-border p-1.5 pb-2 mb-1">
          <label className="relative block">
            <span className="sr-only">{t.findScopeByTitle}</span>
            <InputIcon>
              <Search />
            </InputIcon>
            <Input
              ref={input}
              adornment="leading"
              className="[&::-webkit-search-cancel-button]:appearance-none"
              placeholder={t.findScopeByTitle}
              type="search"
              maxLength={256}
              autoComplete="off"
              autoFocus
              value={title}
              onChange={(event) => {
                const value = event.currentTarget.value;
                setTitle(value);
                if (value.trim() === query) return;
                setRequest(undefined);
                setPage(undefined);
                setError(null);
                setPaginationPending(false);
              }}
              onKeyDown={(event) => {
                if (event.key === "Escape") return;
                // Keep editing keys out of Radix typeahead. Hand navigation back
                // to the menu as soon as the user leaves the field.
                event.stopPropagation();
                if (event.nativeEvent.isComposing) return;
                if (!["ArrowDown", "ArrowUp", "Tab"].includes(event.key)) return;
                event.preventDefault();
                const menu = event.currentTarget.closest('[role="menu"]');
                const items = menu?.querySelectorAll<HTMLElement>(
                  '[role^="menuitem"]:not([data-disabled]):not([disabled])',
                );
                const target =
                  event.key === "ArrowUp"
                    ? items?.[items.length - 1]
                    : items?.[0];
                target?.focus();
              }}
            />
          </label>
        </div>
      )}
      {!list && onSelectById && (
        <DropdownMenuItem disabled>{t.scopeListUnavailable}</DropdownMenuItem>
      )}
      {list && !error && (preview || page) && choices.length === 0 && (
        <DropdownMenuItem disabled>
          <span role="status">
            {query ? t.noScopeMatches : t.noAvailableScopes}
          </span>
        </DropdownMenuItem>
      )}
      <DropdownMenuRadioGroup
        value={active?.scope_id ?? ""}
        onValueChange={onSelect}
        className="overflow-y-auto overscroll-contain"
      >
        {choices.map((scope, index) => (
          <DropdownMenuRadioItem
            key={scope.scope_id}
            value={scope.scope_id}
            title={`${scope.title}\n${scope.scope_id}`}
            onBlur={() => {
              movingFrom.current = null;
            }}
            onKeyDown={(event) => {
              const item = event.currentTarget;
              if (event.key === "ArrowUp" && index === 0 && input.current) {
                event.preventDefault();
                input.current.focus();
              } else if (event.key === "ArrowUp" || event.key === "ArrowDown") {
                movingFrom.current = item;
              } else if (event.key === "Enter" && movingFrom.current === item) {
                // Radix defers roving focus. A fast Enter must never select the
                // old ID while that move is still queued.
                event.preventDefault();
                const group = item.parentElement;
                window.setTimeout(() => {
                  const next = document.activeElement;
                  if (
                    item.isConnected &&
                    next instanceof HTMLElement &&
                    next !== item &&
                    group?.contains(next) &&
                    next.getAttribute("role") === "menuitemradio"
                  ) {
                    next.click();
                  }
                }, 0);
              }
            }}
            className="menu-item"
          >
            <span className="min-w-0">
              <span className="block wrap-anywhere">{scope.title}</span>
              <span
                className={
                  duplicates.has(scope.title) || query
                    ? "meta block"
                    : "sr-only"
                }
              >
                {scope.scope_id}
              </span>
            </span>
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
      {error != null && (
        <DropdownMenuItem disabled>
          {connectionError(error, language)}
        </DropdownMenuItem>
      )}
      {!preview && list && !page && error == null && (
        <DropdownMenuItem disabled>
          <span role="status">{t.loadingScopes}</span>
        </DropdownMenuItem>
      )}
      {(restart || nextCursor) && (
        <DropdownMenuItem
          disabled={paginationPending}
          aria-busy={paginationPending}
          onSelect={(event) => {
            event.preventDefault();
            if (paginationPending) return;
            setPaginationPending(true);
            setRequest({ cursor: restart ? null : (nextCursor ?? null) });
          }}
        >
          {restart
            ? request || page
              ? t.restartScopeSearch
              : t.retryRead
            : language === "zh"
              ? "加载更多空间"
              : "Load more spaces"}
        </DropdownMenuItem>
      )}
      {!exactFirst && exact && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          {exact}
        </>
      )}
      {showActions && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          {showRename && active && (
            <DropdownMenuItem
              className="menu-item context-menu-action"
              onSelect={() => onRename(active)}
            >
              <Pencil aria-hidden="true" />
              {language === "zh" ? "重命名当前空间" : "Rename current space"}
            </DropdownMenuItem>
          )}
          {canCreate && (
            <DropdownMenuItem
              className="menu-item context-menu-action"
              onSelect={onCreate}
            >
              <Plus aria-hidden="true" />
              {language === "zh" ? "创建记忆空间" : "Create memory space"}
            </DropdownMenuItem>
          )}
        </>
      )}
    </>
  );
}

function ExactScopeDialog({
  language,
  current,
  pending,
  onSelect,
  onDismiss,
  returnFocus,
}: {
  language: Language;
  current: boolean;
  pending: boolean;
  onSelect: (id: string) => Promise<void>;
  onDismiss: () => void;
  returnFocus: () => HTMLElement | null;
}) {
  const t = messages[language];
  const inputId = useId();
  const input = useRef<HTMLInputElement>(null);
  const [scopeId, setScopeId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const selectionPending = useRef(false);
  const feedback = error ?? (current ? null : { code: "stale_context" });
  const canSubmit =
    current && !pending && !busy && /\P{White_Space}/u.test(scopeId);

  function close() {
    // A submitted native selection can still switch the active space.
    if (!selectionPending.current) onDismiss();
  }

  async function select() {
    if (!canSubmit || selectionPending.current) return;
    selectionPending.current = true;
    setBusy(true);
    setError(null);
    try {
      // A Scope ID is an exact identifier. Preserve the text as entered.
      await onSelect(scopeId);
    } catch (cause) {
      setError(cause);
      return;
    } finally {
      selectionPending.current = false;
      setBusy(false);
    }
    onDismiss();
  }

  return (
    <Dialog open onOpenChange={(open) => !open && close()}>
      <DialogContent
        returnFocus={returnFocus}
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          input.current?.focus();
        }}
      >
        <form
          className="contents"
          onSubmit={(event) => {
            event.preventDefault();
            void select();
          }}
        >
          <DialogHeader>
            <DialogTitle>{t.selectScopeById}</DialogTitle>
            <DialogCloseButton label={t.closeDialog} disabled={busy} />
          </DialogHeader>
          <DialogBody>
            <DialogDescription>{t.scopeIdHelp}</DialogDescription>
            <Field>
              <FieldLabel htmlFor={inputId}>{t.scopeIdLabel}</FieldLabel>
              <Input
                id={inputId}
                ref={input}
                value={scopeId}
                readOnly={busy || !current}
                autoComplete="off"
                spellCheck={false}
                aria-invalid={(current && error != null) || undefined}
                aria-describedby={
                  feedback != null ? `${inputId}-error` : undefined
                }
                onChange={(event) => {
                  setScopeId(event.target.value);
                  setError(null);
                }}
              />
              {feedback != null && (
                <FieldError id={`${inputId}-error`} role="alert">
                  {connectionError(feedback, language)}
                </FieldError>
              )}
            </Field>
          </DialogBody>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={close}
            >
              {t.cancelAction}
            </Button>
            <Button type="submit" disabled={!canSubmit}>
              {busy ? t.checkingScope : t.selectScopeAction}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
