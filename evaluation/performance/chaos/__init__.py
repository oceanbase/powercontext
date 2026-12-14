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

"""Black-box workload, provider, fault, and probe helpers for native Locust drills."""

import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

FAMILIES = ("topic-memory", "memory", "experience", "profile")
POISON_MARKER = "CHAOS_POISON_PILL"
OUTPUT_CANARY = "CHAOS_MODEL_OUTPUT_CANARY"
LOCAL_API_KEY = "chaos-local-key"
DEFAULT_SEED = 42
DEFAULT_MITMPROXY_SPEC = "mitmproxy==12.3.1"
DEFAULT_LOCUST_SPEC = "locust==2.47.0"


def _integer(name: str, value: int, *, minimum: int | None = None, maximum: int | None = None) -> None:
    if type(value) is not int or (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise ValueError(f"invalid integer: {name}")  # noqa: TRY003


def _number(name: str, value: float, *, minimum: float = 0, maximum: float = float("inf")) -> None:
    if type(value) not in (float, int) or not minimum <= value <= maximum or value == float("inf"):
        raise ValueError(f"invalid number: {name}")  # noqa: TRY003


def _text(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")  # noqa: TRY003


def _optional_path(name: str, value: Path | None) -> None:
    if value is not None and not isinstance(value, Path):
        raise ValueError(f"{name} must be a Path")  # noqa: TRY003


def _http_url(name: str, value: str) -> None:
    _text(name, value)
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError(f"{name} must be an HTTP(S) base URL without credentials, query, or fragment")  # noqa: TRY003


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
