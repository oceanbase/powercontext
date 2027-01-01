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
  useEffect,
  useId,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from "react";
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
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { DesktopState, ScopeDescriptor } from "../generated/ipc";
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
  const scopeSearch = useRef<HTMLInputElement>(null);
  const openingScopeDialog = useRef(false);
  const active = state?.active;
  const activeProfile = state?.profiles.find(
    (profile) => profile.id === active?.connectionId,
  );
  const hasService = !!activeProfile;
  const canListSpaces = canAttemptOperation(active?.report, "list_scopes");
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
                  className="context-menu min-w-[260px] max-w-[360px]"
                  onKeyDown={(event) => {
                    // Arrow Up from the first item returns to the search field.
                    const search = scopeSearch.current;
                    if (event.key !== "ArrowUp" || !search) return;
                    const first = event.currentTarget.querySelector(
                      '[role^="menuitem"]:not([data-disabled])',
                    );
                    if (first && event.target === first) {
                      event.preventDefault();
                      search.focus();
                    }
                  }}
                  onEscapeKeyDown={(event) => {
                    // Escape cancels an IME composition, not the menu.
                    if (isComposingKey(event)) event.preventDefault();
                  }}
                  onCloseAutoFocus={(event) => {
                    if (openingScopeDialog.current) {
                      event.preventDefault();
                      openingScopeDialog.current = false;
                    }
                  }}
                >
                  <ScopeMenu
                    key={active.generation}
                    active={active.scope}
                    generation={active.generation}
                    canList={canListSpaces}
                    list={canListSpaces && open === "scope"}
                    searchInput={scopeSearch}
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
                    onClose={() => setOpen(null)}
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

/**
 * True while a key event belongs to an IME composition. WebKit can report
 * `isComposing` as false on the keydown that commits a composition, so the
 * legacy keyCode 229 is checked as well.
 */
function isComposingKey(event: KeyboardEvent) {
  return event.isComposing || event.keyCode === 229;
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

/** Wait for a pause in typing before asking the Server for title matches. */
const SCOPE_SEARCH_DELAY_MS = 200;

type ScopeRequest = {
  /** Trimmed title fragment. An empty query lists spaces without a filter. */
  query: string;
  cursor: string | null;
  /** True when the user restarted an exhausted or expired pagination. */
  restart: boolean;
  /** Distinguishes retries of an otherwise identical request. */
  attempt: number;
};

type ScopeResults = {
  query: string;
  items: ScopeDescriptor[];
  nextCursor: string | null;
};

function ScopeMenu({
  active,
  generation,
  canList,
  list,
  searchInput,
  canCreate,
  canRename,
  preview,
  language,
  onState,
  onSelect,
  onClose,
  onSelectById,
  onCreate,
  onRename,
}: {
  active: ScopeDescriptor | null;
  generation: number;
  canList: boolean;
  list: boolean;
  searchInput: RefObject<HTMLInputElement | null>;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  onState?: (state: DesktopState) => void;
  onSelect: (scopeId: string) => void;
  onClose: () => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
}) {
  const t = messages[language];
  const searchable = list && !preview;
  const groupId = useId();
  const [text, setText] = useState("");
  // Text committed outside an IME composition; only it is searched.
  const [searchText, setSearchText] = useState("");
  const composing = useRef(false);
  // The Server trims the title query and rejects a blank one.
  const query = searchText.trim();
  const [request, setRequest] = useState<ScopeRequest>({
    query: "",
    cursor: null,
    restart: false,
    attempt: 0,
  });
  const [paginationPending, setPaginationPending] = useState(false);
  const [results, setResults] = useState<ScopeResults>();
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    // Start in the name search. Focus inside the menu keeps Radix from
    // moving it to the menu container.
    if (searchable) searchInput.current?.focus();
  }, [searchable, searchInput]);

  useEffect(() => {
    if (query === request.query) return;
    // Every edit starts again from the first page; clearing is immediate.
    const timer = window.setTimeout(
      () => {
        setPaginationPending(false);
        setRequest({ query, cursor: null, restart: false, attempt: 0 });
      },
      query ? SCOPE_SEARCH_DELAY_MS : 0,
    );
    return () => window.clearTimeout(timer);
  }, [query, request.query]);

  useEffect(() => {
    if (!list || preview) return;
    // A newer request, a new connection generation, or closing the menu
    // retires this response before it can replace the current results.
    let current = true;
    const { query: requested, cursor } = request;
    setError(null);
    void desktopApi.scopes(generation, requested, cursor).then(
      (next) => {
        if (!current) return;
        setResults((previous) => ({
          query: requested,
          items: appendScopes(
            cursor && previous?.query === requested ? previous.items : [],
            next.items,
          ),
          nextCursor: next.next_cursor ?? null,
        }));
        setPaginationPending(false);
      },
      (reason: unknown) => {
        if (current) {
          setError(reason);
          setPaginationPending(false);
        }
        if (onState) void refreshConnectionState(onState);
      },
    );
    return () => {
      current = false;
    };
  }, [request, generation, list, onState, preview]);

  const settled = request.query === query;
  const page = searchable && results?.query === query ? results : undefined;
  const failure = settled ? error : null;
  const loading = searchable && !page && failure == null;
  const nextCursor = page?.nextCursor ?? null;
  // Keep page-one recovery available if the restart itself also fails.
  const restart =
    connectionErrorCode(failure) === "cursor_expired" ||
    (request.restart && (paginationPending || failure != null));
  // Retrying cannot grant a permission the Server has refused.
  const retry =
    !restart &&
    failure != null &&
    request.cursor === null &&
    connectionErrorCode(failure) !== "forbidden";
  const searching = searchable && query !== "";

  const scopes = preview ? previewScopes(language) : (page?.items ?? []);
  const activeListed =
    !!active && scopes.some((scope) => scope.scope_id === active.scope_id);
  const listed = active
    ? scopes.map((scope) =>
        scope.scope_id === active.scope_id ? active : scope,
      )
    : scopes;
  // While searching, an active space outside the results is shown on its own
  // and never counts as a match.
  const separateActive = searching && !activeListed ? active : null;
  const choices =
    !searching && active && !activeListed ? [active, ...listed] : listed;
  const status = !searching
    ? ""
    : loading
      ? t.searchingScopes
      : failure != null || !page
        ? ""
        : choices.length === 0
          ? t.noMatchingScopes(query)
          : t.matchingScopeCount(choices.length, !!nextCursor);
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;

  // Radix moves focus to a hovered item and back to the menu when the pointer
  // leaves it. While the search field has focus, keep it there so typing is
  // not redirected; CSS shows the hover highlight instead.
  function keepSearchFocus(event: ReactPointerEvent) {
    if (event.currentTarget.ownerDocument.activeElement === searchInput.current)
      event.preventDefault();
  }
  const hover = searchable
    ? { onPointerMove: keepSearchFocus, onPointerLeave: keepSearchFocus }
    : {};

  function firstItem(selector: string) {
    return searchInput.current
      ?.closest('[role="menu"]')
      ?.querySelector<HTMLElement>(`${selector}:not([data-disabled])`);
  }

  function renderScope(scope: ScopeDescriptor, match: boolean) {
    return (
      <DropdownMenuRadioItem
        {...hover}
        key={scope.scope_id}
        value={scope.scope_id}
        className="menu-item"
        data-scope-match={match || undefined}
      >
        <span className="min-w-0">
          <span className="block [overflow-wrap:anywhere]">{scope.title}</span>
          {!preview && (
            <small className="block break-all text-muted-foreground">
              {scope.scope_id}
            </small>
          )}
        </span>
      </DropdownMenuRadioItem>
    );
  }

  return (
    <>
      {searchable && (
        <div className="scope-search" role="none">
          <div className="relative">
            <InputIcon>
              <Search />
            </InputIcon>
            <Input
              ref={searchInput}
              type="search"
              adornment="leading"
              value={text}
              maxLength={256}
              autoComplete="off"
              spellCheck={false}
              placeholder={t.searchScopesPlaceholder}
              aria-label={t.searchScopesLabel}
              onChange={(event) => {
                setText(event.target.value);
                const native = event.nativeEvent as InputEvent;
                if (!composing.current && !native.isComposing) {
                  setSearchText(event.target.value);
                }
              }}
              onCompositionStart={() => {
                composing.current = true;
              }}
              onCompositionEnd={(event) => {
                composing.current = false;
                setSearchText(event.currentTarget.value);
              }}
              onKeyDown={(event) => {
                // Keys that drive an IME composition must not act on the menu.
                if (isComposingKey(event.nativeEvent)) {
                  event.stopPropagation();
                  return;
                }
                if (event.key === "Escape" || event.key === "Tab") return;
                // Keep typed characters out of the menu's typeahead.
                event.stopPropagation();
                if (event.key === "ArrowDown") {
                  event.preventDefault();
                  firstItem('[role^="menuitem"]')?.focus();
                } else if (event.key === "Enter") {
                  event.preventDefault();
                  // Select directly only when the match is unambiguous;
                  // otherwise move to the first match to choose by ID.
                  if (
                    searching &&
                    page &&
                    !nextCursor &&
                    choices.length === 1
                  ) {
                    onSelect(choices[0].scope_id);
                    onClose();
                  } else {
                    firstItem("[data-scope-match]")?.focus();
                  }
                }
              }}
            />
          </div>
          <p role="status" className="sr-only">
            {status}
          </p>
        </div>
      )}
      {separateActive && (
        <DropdownMenuRadioGroup
          value={separateActive.scope_id}
          onValueChange={onSelect}
          aria-labelledby={`${groupId}-current`}
        >
          <DropdownMenuLabel id={`${groupId}-current`}>
            {t.currentScopeGroup}
          </DropdownMenuLabel>
          {renderScope(separateActive, false)}
        </DropdownMenuRadioGroup>
      )}
      {separateActive && <DropdownMenuSeparator className="menu-separator" />}
      <DropdownMenuRadioGroup
        value={active?.scope_id ?? ""}
        onValueChange={onSelect}
        aria-labelledby={
          separateActive && choices.length > 0
            ? `${groupId}-matches`
            : undefined
        }
      >
        {separateActive && choices.length > 0 && (
          <DropdownMenuLabel id={`${groupId}-matches`}>
            {t.matchingScopesGroup}
          </DropdownMenuLabel>
        )}
        {choices.map((scope) => renderScope(scope, searching))}
      </DropdownMenuRadioGroup>
      {!canList && !preview && (
        <DropdownMenuItem {...hover} disabled>
          {t.scopeListNotPermitted}
        </DropdownMenuItem>
      )}
      {failure != null && (
        <DropdownMenuItem {...hover} disabled>
          {connectionError(failure, language)}
        </DropdownMenuItem>
      )}
      {loading && (
        <DropdownMenuItem {...hover} disabled>
          {searching ? t.searchingScopes : t.loadingScopes}
        </DropdownMenuItem>
      )}
      {searching && page && choices.length === 0 && failure == null && (
        <DropdownMenuItem {...hover} disabled>
          {t.noMatchingScopes(query)}
        </DropdownMenuItem>
      )}
      {retry && (
        <DropdownMenuItem
          {...hover}
          onSelect={(event) => {
            event.preventDefault();
            setRequest({ ...request, attempt: request.attempt + 1 });
          }}
        >
          {t.retryScopeList}
        </DropdownMenuItem>
      )}
      {settled && (restart || nextCursor) && (
        <DropdownMenuItem
          {...hover}
          disabled={paginationPending}
          aria-busy={paginationPending}
          onSelect={(event) => {
            event.preventDefault();
            if (paginationPending) return;
            setPaginationPending(true);
            setRequest({
              query: request.query,
              cursor: restart ? null : nextCursor,
              restart,
              attempt: request.attempt + 1,
            });
          }}
        >
          {restart ? t.restartScopeSearch : t.loadMoreScopes}
        </DropdownMenuItem>
      )}
      {onSelectById && (
        <>
          {(choices.length > 0 || list || !canList) && (
            <DropdownMenuSeparator className="menu-separator" />
          )}
          <DropdownMenuItem
            {...hover}
            className="menu-item"
            onSelect={onSelectById}
          >
            {t.selectScopeById}
          </DropdownMenuItem>
        </>
      )}
      {showActions && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          {showRename && active && (
            <DropdownMenuItem
              {...hover}
              className="menu-item context-menu-action"
              onSelect={() => onRename(active)}
            >
              <Pencil aria-hidden="true" />
              {language === "zh" ? "重命名当前空间" : "Rename current space"}
            </DropdownMenuItem>
          )}
          {canCreate && (
            <DropdownMenuItem
              {...hover}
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
