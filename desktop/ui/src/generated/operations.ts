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

// Generated from openapi/powercontext.yaml. Do not edit.
export const contractSha256 = "d418e750214b372c28dbb00c90ff41de183286f58129425b5bae3f69501c323e";
export const operations = {
  "list_atomic_memories": {
    "method": "POST",
    "path": "/v1/atomic-memory/list"
  },
  "change_atomic_memory_lifecycle": {
    "method": "POST",
    "path": "/v1/atomic-memory/lifecycle"
  },
  "get_atomic_memory_state": {
    "method": "GET",
    "path": "/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/state"
  },
  "get_liveness": {
    "method": "GET",
    "path": "/health/live"
  },
  "get_readiness": {
    "method": "GET",
    "path": "/health/ready"
  },
  "get_config": {
    "method": "GET",
    "path": "/v1/config"
  },
  "update_config": {
    "method": "PUT",
    "path": "/v1/config"
  },
  "get_server_info": {
    "method": "GET",
    "path": "/v1/server-info"
  },
  "get_capabilities": {
    "method": "GET",
    "path": "/v1/capabilities"
  },
  "list_scopes": {
    "method": "GET",
    "path": "/v1/scopes"
  },
  "create_scope": {
    "method": "POST",
    "path": "/v1/scopes"
  },
  "get_scope": {
    "method": "GET",
    "path": "/v1/scopes/{scope_id}"
  },
  "update_scope": {
    "method": "PUT",
    "path": "/v1/scopes/{scope_id}"
  },
  "get_default_scope": {
    "method": "GET",
    "path": "/v1/scopes/default"
  },
  "remember_memory": {
    "method": "POST",
    "path": "/v1/memory/remember"
  },
  "search_memory": {
    "method": "POST",
    "path": "/v1/memory/search"
  },
  "get_stats": {
    "method": "POST",
    "path": "/v1/stats"
  },
  "replace_artifact": {
    "method": "PUT",
    "path": "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}"
  },
  "get_artifact_revision": {
    "method": "GET",
    "path": "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}"
  },
  "get_connection_identity": {
    "method": "GET",
    "path": "/v1/connection/identity"
  },
  "get_access_principal": {
    "method": "GET",
    "path": "/v1/access/me"
  }
} as const;
