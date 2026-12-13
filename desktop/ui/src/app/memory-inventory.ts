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
  AtomicMemoryState,
  ListAtomicMemoryResponse,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";

type InventoryPage = ListAtomicMemoryResponse & {
  loadingMore?: boolean;
  error?: unknown;
};

export function useMemoryInventory(
  generation: number | undefined,
  lifecycle: AtomicMemoryState | null,
  reload: number,
  onFailure: (error: unknown) => void,
) {
  const [inventory, setInventory] = useState<{
    generation: number;
    lifecycle: AtomicMemoryState | null;
    reload: number;
    page: InventoryPage;
  }>();
  const inFlight = useRef<symbol | null>(null);
  const page =
    inventory &&
    inventory.generation === generation &&
    inventory.lifecycle === lifecycle &&
    inventory.reload === reload
      ? inventory.page
      : undefined;

  useEffect(() => {
    setInventory(undefined);
    if (generation === undefined) return;
    const request = Symbol();
    inFlight.current = request;
    void desktopApi.listMemories(generation, lifecycle, null).then(
      (result) => {
        if (inFlight.current !== request) return;
        inFlight.current = null;
        setInventory({ generation, lifecycle, reload, page: result });
      },
      (error: unknown) => {
        if (inFlight.current !== request) return;
        inFlight.current = null;
        setInventory({
          generation,
          lifecycle,
          reload,
          page: { items: [], next_cursor: null, error },
        });
        onFailure(error);
      },
    );
    return () => {
      inFlight.current = null;
    };
  }, [generation, lifecycle, onFailure, reload]);

  function loadMore() {
    const cursor = page?.next_cursor;
    if (!inventory || generation === undefined || !cursor || inFlight.current)
      return;
    const request = Symbol();
    inFlight.current = request;
    setInventory({
      ...inventory,
      page: { ...inventory.page, loadingMore: true, error: undefined },
    });
    void desktopApi.listMemories(generation, lifecycle, cursor).then(
      (result) => {
        if (inFlight.current !== request) return;
        inFlight.current = null;
        const known = new Set(
          inventory.page.items.map((item) => item.artifact.artifact_id),
        );
        setInventory({
          ...inventory,
          page: {
            items: [
              ...inventory.page.items,
              ...result.items.filter(
                (item) => !known.has(item.artifact.artifact_id),
              ),
            ],
            next_cursor: result.next_cursor,
          },
        });
      },
      (error: unknown) => {
        if (inFlight.current !== request) return;
        inFlight.current = null;
        setInventory({ ...inventory, page: { ...inventory.page, error } });
        onFailure(error);
      },
    );
  }

  return { page, loadMore };
}
