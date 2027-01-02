/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
import { useEffect, useMemo, useRef, useState } from "react";
import {
  COMPARE_LIMIT,
  COMPARE_MODES,
  analyzeCompareModes,
  createCompareModes,
  validateCompareInput,
  type CompareMode,
  type CompareModesState,
  type CompareValidationError,
  type ModeColumnState,
} from "./retrievalCompare";
import { isAccessDenied, service } from "./services";
import type { Hit } from "./types";

type Snapshot = { space: string; scopes: string[]; query: string };
export type RetrieveFn = (
  space: string,
  scopes: string[],
  query: string,
  mode: CompareMode,
  limit: number,
  options?: { signal?: AbortSignal },
) => Promise<{ hits: Hit[] }>;
export type CompareControllerState = {
  active: boolean;
  snapshot: Snapshot | null;
  modes: CompareModesState;
  validationError: CompareValidationError | null;
  accessDeniedError: unknown;
  staleNotice: boolean;
};
const idle = (patch: Partial<CompareControllerState> = {}): CompareControllerState => ({
  active: false,
  snapshot: null,
  modes: createCompareModes("idle"),
  validationError: null,
  accessDeniedError: null,
  staleNotice: false,
  ...patch,
});

// One AbortController per mode plus monotonic run/mode generations: responses from superseded runs,
// retries, or cleared state are dropped, and a 401/403 from any mode clears every column.
export function createCompareRunner(retrieve: RetrieveFn, onChange: (state: CompareControllerState) => void) {
  let state = idle();
  let run = 0;
  const modeRun: Record<CompareMode, number> = { fts: 0, vector: 0, hybrid: 0 };
  const controllers: Partial<Record<CompareMode, AbortController>> = {};
  const emit = (next: CompareControllerState) => onChange((state = next));
  const setMode = (mode: CompareMode, column: ModeColumnState) =>
    emit({ ...state, modes: { ...state.modes, [mode]: column } });
  const reset = (patch: Partial<CompareControllerState>) => {
    for (const mode of COMPARE_MODES) controllers[mode]?.abort();
    run += 1;
    emit(idle(patch));
  };
  const launch = (mode: CompareMode, { space, scopes, query }: Snapshot) => {
    controllers[mode]?.abort();
    const controller = (controllers[mode] = new AbortController());
    const [expectedRun, expectedModeRun] = [run, ++modeRun[mode]];
    const stale = () => controller.signal.aborted || run !== expectedRun || modeRun[mode] !== expectedModeRun;
    retrieve(space, scopes, query, mode, COMPARE_LIMIT, { signal: controller.signal }).then(
      ({ hits }) => stale() || setMode(mode, { status: "success", hits, error: null }),
      (error: unknown) => {
        if (stale()) return;
        if (isAccessDenied(error)) reset({ accessDeniedError: error });
        else setMode(mode, { status: "error", hits: [], error });
      },
    );
  };
  const runCompare = (space: string, scopes: readonly string[], query: string) => {
    const validationError = validateCompareInput(query, scopes);
    if (validationError) {
      emit({ ...state, validationError });
      return false;
    }
    const snapshot = { space, scopes: [...scopes], query: query.trim() };
    reset({ active: true, snapshot, modes: createCompareModes("loading") });
    for (const mode of COMPARE_MODES) launch(mode, snapshot);
    return true;
  };
  const retryMode = (mode: CompareMode) => {
    if (!state.snapshot || state.modes[mode].status !== "error") return false;
    setMode(mode, { status: "loading", hits: [], error: null });
    launch(mode, state.snapshot);
    return true;
  };
  const clear = (options?: { showStaleNotice?: boolean }) =>
    reset({ staleNotice: !!options?.showStaleNotice && (state.staleNotice || state.snapshot !== null) });
  return { runCompare, retryMode, clear };
}

// Space changes remount the Retrieval page, so only document changes need an explicit reset here.
export function useRetrievalCompare(documentChangeSignature: string) {
  const [state, setState] = useState(() => idle());
  const [runner] = useState(() => createCompareRunner(service.retrieve, setState));
  const changes = useRef(documentChangeSignature);
  useEffect(() => () => runner.clear(), [runner]);
  useEffect(() => {
    if (changes.current === documentChangeSignature) return;
    changes.current = documentChangeSignature;
    runner.clear({ showStaleNotice: true });
  }, [documentChangeSignature, runner]);
  const analysis = useMemo(() => analyzeCompareModes(state.modes), [state.modes]);
  return { ...state, ...runner, analysis };
}
