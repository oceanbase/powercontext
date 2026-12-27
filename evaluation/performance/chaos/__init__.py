# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Black-box workload, provider, fault, and phase configuration for the chaos suite."""

import importlib
import json
from dataclasses import dataclass, field
from typing import Any

POISON_MARKER = "CHAOS_POISON_PILL"
OUTPUT_CANARY = "CHAOS_MODEL_OUTPUT_CANARY"
LOCAL_API_KEY = "chaos-local-key"
DEFAULT_SEED = 42
DEFAULT_MITMPROXY_SPEC = "mitmproxy==12.3.1"
DEFAULT_LOCUST_SPEC = "locust==2.47.0"

# Shared HTTP plumbing, not shared provider or fault policy. The memory flow
# lets the pipeline exercise the same hooks without importing mitmproxy.
_CHAT = "/v1/chat/completions"
_RESPONSES = "/v1/responses"
_EMBEDDINGS = "/v1/embeddings"
_MODELS = "/v1/models"


@dataclass
class _MemoryRequest:
    method: str
    path: str
    content: bytes
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class _MemoryResponse:
    status_code: int
    content: bytes
    headers: dict[str, str]


@dataclass
class _MemoryFlow:
    request: _MemoryRequest
    response: _MemoryResponse | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _path(flow: Any) -> str:
    return flow.request.path.partition("?")[0].rstrip("/")


def _respond(flow: Any, status: int, content: bytes, headers: dict[str, str]) -> None:
    if isinstance(flow, _MemoryFlow):
        flow.response = _MemoryResponse(status, content, headers)
    else:
        http = importlib.import_module("mitmproxy.http")
        flow.response = http.Response.make(status, content, headers)


def _respond_json(flow: Any, status: int, body: Any) -> None:
    _respond(flow, status, json.dumps(body, ensure_ascii=False).encode("utf-8"), {"content-type": "application/json"})


def _error_body(code: str) -> dict[str, Any]:
    return {"error": {"message": code, "type": code, "code": code, "param": None}}


def _json_payload(raw: bytes, *, empty: Any = None) -> Any:
    if not raw:
        return empty
    try:
        return json.loads(raw)
    except ValueError:
        return None
