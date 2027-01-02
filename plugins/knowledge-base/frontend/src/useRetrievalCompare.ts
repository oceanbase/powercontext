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
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  COMPARE_LIMIT,
  COMPARE_MODES,
  analyzeCompareModes,
  createIdleCompareState,
  createLoadingCompareState,
  validateCompareInput,
  type CompareMode,
  type CompareModesState,
  type CompareValidationError,
} from "./retrievalCompare";
import { isAccessDenied, service } from "./services";
import type { Hit } from "./types";

export type CompareSnapshot = {
  space: string;
  scopes: string[];
  query: string;
};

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
  snapshot: CompareSnapshot | null;
  modes: CompareModesState;
  validationError: CompareValidationError | null;
  accessDeniedError: unknown;
  staleNotice: boolean;
};

export function createInitialControllerState(): CompareControllerState {
  return {
    active: false,
    snapshot: null,
    modes: createIdleCompareState(),
    validationError: null,
    accessDeniedError: null,
    staleNotice: false,
  };
}

export type CompareRunner = {
  getState(): CompareControllerState;
  runCompare(space: string, scopes: readonly string[], query: string): boolean;
  retryMode(mode: CompareMode): boolean;
  clear(options?: { showStaleNotice?: boolean; preserveValidation?: boolean }): void;
  dispose(): void;
};

/**
 * Pure async state machine for three-way retrieval comparison.
 * Coordinates per-mode AbortControllers, monotonic run/mode generations,
 * single-mode retry, access-denial full-clear, and stale-response rejection.
 */
export function createCompareRunner(
  retrieve: RetrieveFn,
  onStateChange: (state: CompareControllerState) => void,
): CompareRunner {
  let state = createInitialControllerState();
  let runGen = 0;
  const modeGen: Record<CompareMode, number> = { fts: 0, vector: 0, hybrid: 0 };
  const controllers: Partial<Record<CompareMode, AbortController>> = {};

  const emit = (next: CompareControllerState) => {
    state = next;
    onStateChange(next);
  };

  const abortMode = (mode: CompareMode) => {
    controllers[mode]?.abort();
    delete controllers[mode];
  };

  const abortAll = () => {
    for (const mode of COMPARE_MODES) abortMode(mode);
  };

  const isStale = (signal: AbortSignal, expectedRunGen: number, mode: CompareMode, expectedModeGen: number) =>
    signal.aborted || runGen !== expectedRunGen || modeGen[mode] !== expectedModeGen;

  const launchMode = (mode: CompareMode, snap: CompareSnapshot, expectedRunGen: number, expectedModeGen: number) => {
    abortMode(mode);
    const controller = new AbortController();
    controllers[mode] = controller;

    void retrieve(snap.space, snap.scopes, snap.query, mode, COMPARE_LIMIT, { signal: controller.signal }).then(
      (data) => {
        if (isStale(controller.signal, expectedRunGen, mode, expectedModeGen)) return;
        delete controllers[mode];
        emit({
          ...state,
          modes: {
            ...state.modes,
            [mode]: { status: "success", hits: data.hits, error: null },
          },
        });
      },
      (error: unknown) => {
        if (isStale(controller.signal, expectedRunGen, mode, expectedModeGen)) return;
        delete controllers[mode];
        if (isAccessDenied(error)) {
          // 401/403 must immediately cancel sibling requests and clear all displayed results.
          abortAll();
          runGen += 1;
          emit({
            active: false,
            snapshot: null,
            modes: createIdleCompareState(),
            validationError: null,
            accessDeniedError: error,
            staleNotice: false,
          });
          return;
        }
        emit({
          ...state,
          modes: {
            ...state.modes,
            [mode]: { status: "error", hits: [], error },
          },
        });
      },
    );
  };

  const clear = (options?: { showStaleNotice?: boolean; preserveValidation?: boolean }) => {
    const hadRun = state.active || state.snapshot !== null;
    abortAll();
    runGen += 1;
    emit({
      active: false,
      snapshot: null,
      modes: createIdleCompareState(),
      validationError: options?.preserveValidation ? state.validationError : null,
      accessDeniedError: null,
      staleNotice: options?.showStaleNotice ? state.staleNotice || hadRun : false,
    });
  };

  const runCompare = (space: string, scopes: readonly string[], query: string) => {
    const validationError = validateCompareInput(query, scopes);
    if (validationError) {
      emit({
        ...state,
        validationError,
      });
      return false;
    }

    abortAll();
    runGen += 1;
    const currentRunGen = runGen;
    for (const mode of COMPARE_MODES) modeGen[mode] = 1;

    const snapshot: CompareSnapshot = {
      space,
      scopes: [...scopes],
      query: query.trim(),
    };

    emit({
      active: true,
      snapshot,
      modes: createLoadingCompareState(),
      validationError: null,
      accessDeniedError: null,
      staleNotice: false,
    });

    for (const mode of COMPARE_MODES) {
      launchMode(mode, snapshot, currentRunGen, 1);
    }
    return true;
  };

  const retryMode = (mode: CompareMode) => {
    if (!state.active || !state.snapshot || state.modes[mode].status !== "error") return false;
    const currentRunGen = runGen;
    modeGen[mode] += 1;
    const currentModeGen = modeGen[mode];
    const snapshot = state.snapshot;

    emit({
      ...state,
      modes: {
        ...state.modes,
        [mode]: { status: "loading", hits: [], error: null },
      },
    });

    launchMode(mode, snapshot, currentRunGen, currentModeGen);
    return true;
  };

  const dispose = () => {
    abortAll();
    runGen += 1;
  };

  return {
    getState: () => state,
    runCompare,
    retryMode,
    clear,
    dispose,
  };
}

export function useRetrievalCompare({
  space,
  scopes,
  query,
  documentChangeSignature,
  retrieveFn = service.retrieve,
}: {
  space: string;
  scopes: string[];
  query: string;
  documentChangeSignature: string;
  retrieveFn?: RetrieveFn;
}) {
  const [state, setState] = useState<CompareControllerState>(createInitialControllerState);
  const runnerRef = useRef<CompareRunner | null>(null);
  if (!runnerRef.current) {
    runnerRef.current = createCompareRunner(retrieveFn, setState);
  }

  useEffect(() => {
    return () => {
      runnerRef.current?.dispose();
    };
  }, []);

  const prevSpaceRef = useRef(space);
  useEffect(() => {
    if (prevSpaceRef.current !== space) {
      prevSpaceRef.current = space;
      runnerRef.current?.clear({ showStaleNotice: false });
    }
  }, [space]);

  const prevDocChangesRef = useRef(documentChangeSignature);
  useEffect(() => {
    if (prevDocChangesRef.current !== documentChangeSignature) {
      prevDocChangesRef.current = documentChangeSignature;
      runnerRef.current?.clear({ showStaleNotice: true });
    }
  }, [documentChangeSignature]);

  const runCompare = useCallback(
    () => runnerRef.current?.runCompare(space, scopes, query) ?? false,
    [space, scopes, query],
  );

  const retryMode = useCallback((mode: CompareMode) => runnerRef.current?.retryMode(mode) ?? false, []);

  const clear = useCallback(
    (options?: { showStaleNotice?: boolean; preserveValidation?: boolean }) => runnerRef.current?.clear(options),
    [],
  );

  const analysis = useMemo(() => analyzeCompareModes(state.modes), [state.modes]);

  return {
    ...state,
    analysis,
    runCompare,
    retryMode,
    clear,
  };
}
