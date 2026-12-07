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

import type { DesktopState } from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionErrorCode } from "./connection-messages";

export async function selectDefaultScope(
  checked: DesktopState,
  profileId: string,
): Promise<DesktopState> {
  const active = checked.active;
  if (active?.connectionId !== profileId)
    throw { code: "compatibility_unverified" };
  if (!active.report.compatibilityVerified) {
    const { discovery, connectionIdentity, liveness } = active.report;
    const tlsError = [
      discovery?.error,
      connectionIdentity?.error,
      liveness.error,
    ].find((error) => error?.code === "tls");
    throw tlsError ?? { code: "compatibility_unverified" };
  }

  try {
    const scope = await desktopApi.defaultScope(active.generation);
    const selected = await desktopApi.selectScope(
      active.generation,
      scope.scope_id,
    );
    if (
      selected.active?.connectionId !== profileId ||
      selected.active.scope?.scope_id !== scope.scope_id ||
      !selected.active.report.compatibilityVerified
    )
      throw { code: "stale_context" };
    return selected;
  } catch (error) {
    const code = connectionErrorCode(error);
    if (code !== "not_found" && code !== "forbidden") throw error;

    // Identity revalidation can return these codes too, after invalidating the session.
    const current = await desktopApi.state();
    if (
      current.active?.generation !== active.generation ||
      current.active.connectionId !== profileId ||
      !current.active.report.compatibilityVerified
    )
      throw error;
    return current;
  }
}
