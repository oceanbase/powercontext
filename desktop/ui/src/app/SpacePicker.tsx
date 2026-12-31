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
import { Check, Hash, Pencil, Plus, Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { PageFeedback } from "@/components/ui/feedback";
import { Field, FieldError, FieldLabel } from "@/components/ui/field";
import { Input, InputIcon } from "@/components/ui/input";
import { PopoverClose } from "@/components/ui/popover";
import type {
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionError, connectionErrorCode } from "./connection-messages";
import { refreshConnectionState } from "./context";
import { messages, type Language } from "./messages";
import { previewScopes } from "./preview-data";

type Props = {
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
};

type SpaceRequest = { text: string; cursor: string | null; debounce?: boolean };
type Results = { page?: ScopePage; error?: unknown; loading: boolean };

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

function SpaceLabel({
  scope,
  selected,
}: {
  scope: ScopeDescriptor;
  selected: boolean;
}) {
  return (
    <>
      <span className="grid min-w-0 flex-1 wrap-anywhere whitespace-pre-wrap">
        <span>{scope.title}</span>
        <small className="font-[family-name:var(--pc-font-mono)] text-[length:var(--pc-text-mono)] leading-[var(--pc-leading-mono)] font-normal text-muted-foreground">
          {scope.scope_id}
        </small>
      </span>
      {selected && (
        <Check
          aria-hidden="true"
          className="size-4 shrink-0 [stroke-width:var(--pc-controls-icon-stroke)]"
        />
      )}
    </>
  );
}

export function SpacePicker({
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
}: Props) {
  const t = messages[language];
  const inputId = useId();
  const listId = useId();
  const input = useRef<HTMLInputElement>(null);
  const highlighted = useRef<HTMLLIElement>(null);
  const [highlight, setHighlight] = useState<
    { scopeId: string } | { pageStart: number }
  >();
  const [composing, setComposing] = useState(false);
  const [request, setRequest] = useState<SpaceRequest>({
    text: "",
    cursor: null,
  });
  const [{ page, error, loading }, setResults] = useState<Results>({
    loading: true,
  });
  const query = request.text.trim();
  const tooLong = Array.from(query).length > 256;

  useEffect(() => {
    if (!list || preview || composing || tooLong) return;
    let current = true;
    const load = () => {
      void desktopApi.scopes(generation, query, request.cursor).then(
        (next) => {
          if (!current) return;
          setResults((previous) => ({
            loading: false,
            page: {
              ...next,
              items: appendScopes(
                request.cursor ? (previous.page?.items ?? []) : [],
                next.items,
              ),
            },
          }));
        },
        (reason: unknown) => {
          if (current) {
            setResults((previous) => ({
              ...previous,
              loading: false,
              error: reason,
            }));
          }
          if (onState) {
            // Native identity checks can retire the connection after Escape.
            void refreshConnectionState((next) => {
              if (current || (!next.active && next.generation > generation))
                onState(next);
            });
          }
        },
      );
    };
    const timer =
      query && request.debounce ? window.setTimeout(load, 200) : undefined;
    if (timer === undefined) load();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [request, query, composing, tooLong, generation, list, onState, preview]);

  const code = connectionErrorCode(error);
  const unavailable = !list || code === "forbidden";
  const showList = !unavailable && !tooLong;
  const pending = !preview && loading;
  const nextCursor = page?.next_cursor;
  const restart =
    code === "cursor_expired" ||
    (page && !request.cursor && (pending || error != null));
  const spaces = preview
    ? previewScopes(language).filter((scope) => scope.title.includes(query))
    : (page?.items ?? []);
  // Pin an off-page selection only in the unfiltered list.
  const choices =
    active &&
    !query &&
    showList &&
    !spaces.some((scope) => scope.scope_id === active.scope_id)
      ? [active, ...spaces]
      : spaces;
  // The pinned row can move when a page arrives. Resolve both the first
  // appended result and any keyboard override by ID in the displayed list.
  const highlightId =
    highlight && "pageStart" in highlight
      ? spaces[highlight.pageStart]?.scope_id
      : highlight?.scopeId;
  const index = choices.findIndex((scope) => scope.scope_id === highlightId);
  const choice = showList ? choices[index] : undefined;

  useEffect(() => {
    highlighted.current?.scrollIntoView({ block: "nearest" });
  }, [index, choice]);

  function search(text: string) {
    setHighlight(undefined);
    setResults({ loading: true });
    setRequest({ text, cursor: null, debounce: true });
  }

  function highlightAt(position: number) {
    const scope = choices[position];
    if (scope) setHighlight({ scopeId: scope.scope_id });
  }

  function loadPage() {
    if (pending) return;
    const cursor = restart ? null : (nextCursor ?? null);
    input.current?.focus();
    setHighlight(cursor ? { pageStart: spaces.length } : undefined);
    setResults({ page, loading: true });
    setRequest({ text: request.text, cursor });
  }

  return (
    <>
      {list && (
        <Field className="shrink-0 px-2 pt-2 pb-3">
          <div className="flex items-center justify-between gap-2">
            <FieldLabel htmlFor={inputId}>{t.searchSpaceTitle}</FieldLabel>
            <span
              role="status"
              className="text-[length:var(--pc-text-caption)] text-muted-foreground"
            >
              {query &&
                showList &&
                !pending &&
                error == null &&
                choices.length > 0 &&
                (language === "zh"
                  ? `已显示 ${choices.length} 项`
                  : `Showing ${choices.length}`)}
            </span>
          </div>
          <div className="relative">
            <InputIcon>
              <Search />
            </InputIcon>
            <Input
              ref={input}
              id={inputId}
              role="combobox"
              autoFocus
              aria-controls={showList ? listId : undefined}
              aria-expanded={showList}
              aria-autocomplete="list"
              aria-activedescendant={choice ? `${listId}-${index}` : undefined}
              aria-invalid={tooLong || undefined}
              aria-describedby={tooLong ? `${inputId}-error` : undefined}
              adornment="both"
              autoComplete="off"
              spellCheck={false}
              readOnly={unavailable}
              value={request.text}
              onChange={(event) => search(event.target.value)}
              onCompositionStart={() => setComposing(true)}
              onCompositionEnd={() => setComposing(false)}
              onBlur={() => setHighlight(undefined)}
              onKeyDown={(event) => {
                if (!showList || composing || event.nativeEvent.isComposing)
                  return;
                const last = choices.length - 1;
                if (event.key === "ArrowDown") {
                  event.preventDefault();
                  highlightAt(Math.min(index + 1, last));
                } else if (event.key === "ArrowUp") {
                  event.preventDefault();
                  highlightAt(index < 0 ? last : Math.max(index - 1, 0));
                } else if (event.key === "Enter" && choice) {
                  event.preventDefault();
                  onSelect(choice.scope_id);
                }
              }}
            />
            {request.text && !unavailable && (
              <Button
                type="button"
                variant="field-icon"
                size="icon-sm"
                className="absolute top-0 right-0"
                aria-label={t.clearSpaceSearch}
                onClick={() => {
                  search("");
                  input.current?.focus();
                }}
              >
                <X aria-hidden="true" />
              </Button>
            )}
          </div>
          {tooLong && (
            <FieldError id={`${inputId}-error`} role="alert">
              {t.spaceSearchTooLong}
            </FieldError>
          )}
        </Field>
      )}
      <div className="space-picker-body">
        {unavailable && (
          <div role="status" className="space-picker-results">
            {active && (
              <div className="flex items-center gap-2 px-3 py-2">
                <SpaceLabel scope={active} selected />
              </div>
            )}
            <PageFeedback
              compact
              kind="unavailable"
              title={list ? t.spaceListForbidden : t.spaceListUnavailable}
            />
          </div>
        )}
        {showList && (
          <div className="space-picker-results">
            <ul
              id={listId}
              role="listbox"
              aria-label={t.chooseSpace}
              aria-busy={pending}
            >
              {choices.map((scope, i) => (
                <li
                  key={scope.scope_id}
                  id={`${listId}-${i}`}
                  role="option"
                  ref={index === i ? highlighted : undefined}
                  aria-selected={scope.scope_id === active?.scope_id}
                  data-highlighted={index === i || undefined}
                  className="flex cursor-pointer items-center gap-2 rounded-sm px-3 py-2 text-[length:var(--pc-text-dropdown)] leading-[var(--pc-leading-dropdown)] hover:bg-accent aria-selected:bg-accent aria-selected:font-medium data-[highlighted]:bg-accent data-[highlighted]:outline-1 data-[highlighted]:-outline-offset-1 data-[highlighted]:outline-primary"
                  onClick={() => onSelect(scope.scope_id)}
                >
                  <SpaceLabel
                    scope={scope}
                    selected={scope.scope_id === active?.scope_id}
                  />
                </li>
              ))}
            </ul>
            {pending ? (
              <PageFeedback compact kind="loading" title={t.loadingScopes} />
            ) : error != null ? (
              <PageFeedback
                compact
                kind="error"
                title={connectionError(error, language)}
              />
            ) : (
              !choices.length && (
                <div role="status">
                  <PageFeedback
                    compact
                    kind="empty"
                    title={query ? t.noMatchingSpaces : t.noSpaces}
                  />
                </div>
              )
            )}
            {(restart || nextCursor || error != null) && (
              <div className="p-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="w-full"
                  disabled={pending}
                  aria-busy={pending}
                  onClick={loadPage}
                >
                  {restart
                    ? t.restartScopeSearch
                    : nextCursor
                      ? t.loadMoreSpaces
                      : t.retryConnection}
                </Button>
              </div>
            )}
          </div>
        )}
        {(onSelectById || (active && canRename) || canCreate) && (
          <div className="mt-1 grid shrink-0 gap-1 border-t border-border p-1">
            {onSelectById && (
              <PopoverClose asChild>
                <Button
                  variant="ghost"
                  size="sm"
                  className="justify-start"
                  onClick={onSelectById}
                >
                  <Hash aria-hidden="true" />
                  {t.selectScopeById}
                </Button>
              </PopoverClose>
            )}
            {active && canRename && (
              <PopoverClose asChild>
                <Button
                  variant="ghost"
                  size="sm"
                  className="justify-start"
                  onClick={() => onRename(active)}
                >
                  <Pencil aria-hidden="true" />
                  {language === "zh"
                    ? "重命名当前空间"
                    : "Rename current space"}
                </Button>
              </PopoverClose>
            )}
            {canCreate && (
              <PopoverClose asChild>
                <Button
                  variant="ghost"
                  size="sm"
                  className="justify-start"
                  onClick={onCreate}
                >
                  <Plus aria-hidden="true" />
                  {language === "zh" ? "创建记忆空间" : "Create memory space"}
                </Button>
              </PopoverClose>
            )}
          </div>
        )}
      </div>
    </>
  );
}
