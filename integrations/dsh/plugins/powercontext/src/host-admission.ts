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

import type { IncomingMessage } from 'node:http'

export interface HostPeer {
  readonly principal?: { readonly kind?: string }
}

export interface HostConnection {
  requestRejection?(request: IncomingMessage): 401 | 403 | undefined
  admit?(request: IncomingMessage): { rejection?: 401 | 403; peer?: HostPeer }
  readonly allowsRemoteAuthorities?: boolean
}

/**
 * DSH 0.3 authenticates required WebServer routes before passing their peer.
 * Older servers call the handler with two arguments and leave admission to us.
 */
export function ownerRejection(
  connection: HostConnection, request: IncomingMessage, peer?: HostPeer, requirePrincipal = false,
): 401 | 403 | undefined {
  const rejection = connection.requestRejection?.(request)
  if (rejection !== undefined) return rejection
  if (peer !== undefined) return peer?.principal?.kind === 'owner' ? undefined : 403
  if (!connection.requestRejection) return 401
  if (connection.admit) {
    const admission = connection.admit(request)
    return admission.rejection ?? (admission.peer?.principal?.kind === 'owner' ? undefined : 403)
  }
  // The original browser-only gate cannot attest a principal for native updates.
  return requirePrincipal ? 403 : undefined
}
