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

"""Non-sensitive local Server model configuration inspection, verification, and staging readback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import stat
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx2
from pydantic import AnyHttpUrl, SecretStr

from powercontext.env_file import environment_context
from powercontext.ops.protocol import OpsError, digest

CAPABILITIES = frozenset({"generation", "embedding"})
MODEL_PROTOCOLS = frozenset({"openai_chat", "openai_responses", "anthropic"})
STAGING_FILENAME = "agent-model-staging.json"
_MAX_STAGING_BYTES = 64 * 1024
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_MODELS_RETURNED = 256
_PROBE_TIMEOUT_SECONDS = 15.0
_PREFIX = "POWERCONTEXT_SERVER_INFERENCE_"
_KNOWN_MODEL_PREFIXES = (
    "openai-chat:",
    "openai-responses:",
    "openai:",
    "anthropic:",
    "qwen:",
    "kimi:",
    "grok:",
    "google-gla:",
    "google-vertex:",
    "claude-cli:",
    "gemini-cli:",
)
_FORBIDDEN_STAGING_KEY_TOKENS = (
    "api_key",
    "apikey",
    "authorization",
    "bearer",
    "credential",
    "headers",
    "password",
    "secret",
    "token",
    "x-api-key",
)
_AMBIENT_CLEAR_PREFIX = "POWERCONTEXT_SERVER_"


def normalize_endpoint(value: object) -> str:
    """Validate and normalize an inference HTTP(S) base URL without userinfo, query, or fragment."""

    if not isinstance(value, str):
        raise OpsError("endpoint_invalid")
    endpoint = value.strip()
    if not endpoint or len(endpoint) > 2048 or "?" in endpoint or "#" in endpoint:
        raise OpsError("endpoint_invalid")
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in endpoint):
        raise OpsError("endpoint_invalid")
    try:
        parts = urlsplit(endpoint)
    except ValueError as error:
        raise OpsError("endpoint_invalid") from error
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise OpsError("endpoint_invalid")
    try:
        port = parts.port
    except ValueError as error:
        raise OpsError("endpoint_invalid") from error
    if port == 0:
        raise OpsError("endpoint_invalid")
    return endpoint.rstrip("/")


def validate_secret_value(value: object) -> str:
    """Validate an API key value without logging or retaining its content."""

    if not isinstance(value, str):
        raise OpsError("credential_missing")
    if not value or not value.strip() or len(value) > 2048:
        raise OpsError("credential_missing")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise OpsError("invalid_request")
    return value


def validate_model_name(value: object) -> str:
    """Validate a user-entered or provider-supplied model identifier."""

    if not isinstance(value, str):
        raise OpsError("invalid_request")
    model = value.strip()
    if not model or len(model) > 256:
        raise OpsError("invalid_request")
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in model):
        raise OpsError("invalid_request")
    return model


def validate_capability(value: object) -> Literal["generation", "embedding"]:
    if value == "generation":
        return "generation"
    if value == "embedding":
        return "embedding"
    raise OpsError("invalid_request")


def validate_protocol(value: object, *, capability: Literal["generation", "embedding"]) -> str:
    if not isinstance(value, str) or value not in MODEL_PROTOCOLS:
        raise OpsError("invalid_request")
    if capability == "embedding" and value == "anthropic":
        raise OpsError("capability_unsupported")
    return value


def strip_known_prefix(model_id: str) -> tuple[str | None, str]:
    for prefix in _KNOWN_MODEL_PREFIXES:
        if model_id.startswith(prefix):
            return prefix[:-1], model_id[len(prefix) :]
    return None, model_id


def prefixed_model_id(protocol: str, model_name: str, *, capability: Literal["generation", "embedding"]) -> str:
    validate_protocol(protocol, capability=capability)
    clean_name = validate_model_name(model_name)
    _, bare_name = strip_known_prefix(clean_name)
    if not bare_name:
        raise OpsError("invalid_request")
    if capability == "embedding":
        return f"openai:{bare_name}"
    return f"{protocol.replace('_', '-')}:{bare_name}"


def embedding_profile_id(model_id: str, dimension: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", model_id.lower()).strip("-") or "embedding"
    return f"{slug}-{dimension}-unit-v1"


def build_role_headers(protocol: str, api_key: str) -> dict[str, str]:
    secret = validate_secret_value(api_key)
    if protocol == "anthropic":
        return {"x-api-key": secret}
    return {"Authorization": f"Bearer {secret}"}


def resolve_headers_from_env(
    values: Mapping[str, str],
    *,
    capability: Literal["generation", "embedding"],
    protocol: str | None = None,
) -> dict[str, str] | None:
    """Resolve existing non-logged auth headers from protected server environment values."""

    header_key = f"{_PREFIX}{capability.upper()}_HEADERS"
    raw_headers = next((val for key, val in values.items() if key.casefold() == header_key.casefold()), None)
    if raw_headers:
        try:
            parsed = json.loads(raw_headers)
        except ValueError:
            parsed = None
        if (
            isinstance(parsed, dict)
            and parsed
            and all(isinstance(k, str) and isinstance(v, str) and v for k, v in parsed.items())
        ):
            return dict(parsed)

    # Support existing installations using standard provider key env vars.
    effective_protocol = protocol or _protocol_from_env(values, capability=capability)
    if effective_protocol == "anthropic":
        key = next((val for key, val in values.items() if key.casefold() == "anthropic_api_key" and val), None)
        if key:
            return {"x-api-key": key}
    else:
        key = next((val for key, val in values.items() if key.casefold() == "openai_api_key" and val), None)
        if key:
            return {"Authorization": f"Bearer {key}"}
    return None


def _protocol_from_model(model_id: str | None) -> str | None:
    if not model_id:
        return None
    adapter, _ = strip_known_prefix(model_id)
    if adapter == "anthropic":
        return "anthropic"
    if adapter in {"openai-responses", "grok"}:
        return "openai_responses"
    if adapter in {"openai", "openai-chat", "qwen", "kimi"}:
        return "openai_chat"
    return None


def _protocol_from_env(values: Mapping[str, str], *, capability: Literal["generation", "embedding"]) -> str | None:
    key_name = f"{_PREFIX}{capability.upper()}_MODEL"
    model_id = next((val for key, val in values.items() if key.casefold() == key_name.casefold()), None)
    return _protocol_from_model(model_id)


def _header_digest(headers: Mapping[str, str] | None) -> str | None:
    if not headers:
        return None
    canonical_items = sorted((k.casefold(), v) for k, v in headers.items())
    return hashlib.sha256(json.dumps(canonical_items).encode("utf-8")).hexdigest()


def summarize_model_configuration(
    values: Mapping[str, str],
    *,
    data_dir: Path | None = None,
    managed: bool = False,
) -> dict[str, Any]:
    """Extract non-sensitive generation and embedding configuration summary from environment values."""

    from powercontext.ops.local_policy import _ambient_configuration_names
    from powercontext.server.configuration import ServerConfigurationError, server_settings_context

    try:
        with (
            environment_context({}, clear=_ambient_configuration_names()),
            server_settings_context(environment=values, data_dir=data_dir, managed=managed) as settings,
        ):
            inference = settings.inference
    except (ServerConfigurationError, OSError, ValueError) as error:
        raise OpsError("configuration_invalid") from error

    gen_model_id = inference.generation_model
    gen_configured = gen_model_id is not None
    gen_adapter = strip_known_prefix(gen_model_id)[0] if gen_model_id else None
    gen_protocol = _protocol_from_model(gen_model_id) if gen_configured else None
    _, gen_display = strip_known_prefix(gen_model_id) if gen_model_id else (None, None)
    gen_endpoint = (
        str(inference.generation_base_url).rstrip("/")
        if inference.generation_base_url is not None
        else (
            "https://api.anthropic.com"
            if gen_adapter == "anthropic"
            else "https://api.openai.com/v1"
            if gen_adapter in {"openai", "openai-chat", "openai-responses"}
            else None
        )
        if gen_configured
        else None
    )
    gen_headers = resolve_headers_from_env(values, capability="generation", protocol=gen_protocol)

    emb_model_id = inference.embedding_model
    emb_configured = (
        emb_model_id is not None
        and inference.embedding_profile_id is not None
        and inference.embedding_dimension is not None
    )
    emb_adapter = strip_known_prefix(emb_model_id)[0] if emb_model_id else None
    emb_protocol = _protocol_from_model(emb_model_id) if emb_configured else None
    _, emb_display = strip_known_prefix(emb_model_id) if emb_model_id else (None, None)
    emb_endpoint = (
        str(inference.embedding_base_url).rstrip("/")
        if inference.embedding_base_url is not None
        else (
            "https://api.openai.com/v1"
            if emb_configured and emb_adapter in {"openai", "openai-chat", "openai-responses"}
            else None
        )
    )
    emb_headers = resolve_headers_from_env(values, capability="embedding", protocol=emb_protocol)

    generation_summary = {
        "configured": gen_configured,
        "protocol": gen_protocol,
        "model": gen_display,
        "model_id": gen_model_id,
        "endpoint": gen_endpoint,
        "has_credential": bool(gen_headers),
        "dimension": None,
        "profile_id": None,
    }
    embedding_summary = {
        "configured": emb_configured,
        "protocol": emb_protocol,
        "model": emb_display,
        "model_id": emb_model_id,
        "endpoint": emb_endpoint,
        "has_credential": bool(emb_headers),
        "dimension": inference.embedding_dimension if emb_configured else None,
        "profile_id": inference.embedding_profile_id if emb_configured else None,
    }
    generation_revision = digest({
        "generation": generation_summary,
        "generation_credential": _header_digest(gen_headers),
    })
    embedding_revision = digest({
        "embedding": embedding_summary,
        "embedding_credential": _header_digest(emb_headers),
    })
    revision = digest({
        "generation": generation_summary,
        "generation_credential": _header_digest(gen_headers),
        "embedding": embedding_summary,
        "embedding_credential": _header_digest(emb_headers),
    })
    generation_summary["revision"] = generation_revision
    embedding_summary["revision"] = embedding_revision
    staging = (
        read_agent_model_staging(data_dir / STAGING_FILENAME)
        if data_dir is not None
        else {
            "path": None,
            "generation": None,
            "embedding": None,
            "error": None,
        }
    )
    return {
        "generation": generation_summary,
        "embedding": embedding_summary,
        "revision": revision,
        "staging": staging,
    }


def _contains_secret_field(value: object) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            key_str = str(key).casefold()
            if any(token in key_str for token in _FORBIDDEN_STAGING_KEY_TOKENS):
                return True
            if _contains_secret_field(item):
                return True
    elif isinstance(value, list):
        return any(_contains_secret_field(item) for item in value)
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("Bearer ", "bearer ", "sk-", "sk_")):
            return True
    return False


def _validate_staged_entry(value: object, *, capability: Literal["generation", "embedding"]) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OpsError("invalid_request")
    entry_map = cast(dict[str, Any], value)
    allowed = {"endpoint", "model", "protocol"} | ({"dimension"} if capability == "embedding" else set())
    if not set(entry_map) <= allowed:
        raise OpsError("invalid_request")
    endpoint = normalize_endpoint(entry_map.get("endpoint"))
    model = validate_model_name(entry_map.get("model"))
    raw_protocol = entry_map.get("protocol", "openai_chat")
    protocol = validate_protocol(raw_protocol, capability=capability)
    entry: dict[str, Any] = {
        "protocol": protocol,
        "endpoint": endpoint,
        "model": model,
        "dimension": None,
    }
    if capability == "embedding" and entry_map.get("dimension") is not None:
        dimension = entry_map["dimension"]
        if type(dimension) is not int or dimension < 1:
            raise OpsError("invalid_request")
        entry["dimension"] = dimension
    return entry


def read_agent_model_staging(path: Path) -> dict[str, Any]:
    """Read the optional non-sensitive Agent model staging file cleanly without leaking secrets."""

    result: dict[str, Any] = {
        "path": str(path),
        "generation": None,
        "embedding": None,
        "error": None,
    }
    try:
        info = path.lstat()
    except FileNotFoundError:
        return result
    except OSError:
        result["error"] = "invalid_request"
        return result
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_STAGING_BYTES:
        result["error"] = "invalid_request"
        return result
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        result["error"] = "invalid_request"
        return result
    if not isinstance(payload, dict):
        result["error"] = "invalid_request"
        return result
    if _contains_secret_field(payload):
        result["error"] = "credential_exposed_in_staging"
        return result
    if not set(payload) <= {"format_version", "generation", "embedding"}:
        result["error"] = "invalid_request"
        return result
    if "format_version" in payload and (type(payload["format_version"]) is not int or payload["format_version"] != 1):
        result["error"] = "invalid_request"
        return result
    try:
        result["generation"] = _validate_staged_entry(payload.get("generation"), capability="generation")
        result["embedding"] = _validate_staged_entry(payload.get("embedding"), capability="embedding")
    except OpsError as error:
        result["error"] = error.code
        result["generation"] = None
        result["embedding"] = None
    return result


def clear_staged_capability(path: Path, *, capability: Literal["generation", "embedding"]) -> None:
    """Remove an applied capability from the Agent staging file once committed."""

    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_STAGING_BYTES:
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return
    if not isinstance(payload, dict) or _contains_secret_field(payload):
        return
    payload.pop(capability, None)
    if payload.get("generation") is None and payload.get("embedding") is None:
        with suppress(OSError):
            path.unlink()
    else:
        with suppress(OSError):
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _pop_case_insensitive(values: dict[str, str], keys: set[str]) -> None:
    lowered = {key.casefold() for key in keys}
    for key in list(values):
        if key.casefold() in lowered:
            values.pop(key, None)


def _apply_generation_options(
    next_values: dict[str, str],
    options: Mapping[str, Any],
    secrets: Mapping[str, str],
    placeholder_secrets: bool,
) -> None:
    if options.get("generation_clear"):
        for key in list(next_values):
            if key.casefold().startswith(f"{_PREFIX}generation_".casefold()):
                next_values.pop(key, None)
        return
    if "generation_model" not in options:
        return
    protocol = validate_protocol(options.get("generation_protocol", "openai_chat"), capability="generation")
    endpoint = normalize_endpoint(options.get("generation_base_url"))
    model_id = prefixed_model_id(protocol, options["generation_model"], capability="generation")
    headers = _resolve_update_headers(
        next_values,
        capability="generation",
        protocol=protocol,
        endpoint=endpoint,
        use_env_credential=bool(options.get("generation_use_env_credential", False)),
        api_key=secrets.get("generation_api_key"),
        placeholder=placeholder_secrets,
    )
    _pop_case_insensitive(
        next_values,
        {f"{_PREFIX}GENERATION_MODEL", f"{_PREFIX}GENERATION_BASE_URL", f"{_PREFIX}GENERATION_HEADERS"},
    )
    next_values[f"{_PREFIX}GENERATION_MODEL"] = model_id
    next_values[f"{_PREFIX}GENERATION_BASE_URL"] = endpoint
    next_values[f"{_PREFIX}GENERATION_HEADERS"] = json.dumps(headers, ensure_ascii=False, separators=(",", ":"))


def _apply_embedding_options(
    next_values: dict[str, str],
    options: Mapping[str, Any],
    secrets: Mapping[str, str],
    placeholder_secrets: bool,
) -> None:
    if options.get("embedding_clear"):
        for key in list(next_values):
            if key.casefold().startswith(f"{_PREFIX}embedding_".casefold()):
                next_values.pop(key, None)
        return
    if "embedding_model" not in options:
        return
    protocol = validate_protocol(options.get("embedding_protocol", "openai_chat"), capability="embedding")
    endpoint = normalize_endpoint(options.get("embedding_base_url"))
    model_id = prefixed_model_id(protocol, options["embedding_model"], capability="embedding")
    dimension = options.get("embedding_dimension")
    if type(dimension) is not int or dimension < 1:
        raise OpsError("invalid_request")
    previous = {key.upper(): value for key, value in next_values.items()}
    same_vector = (
        previous.get(f"{_PREFIX}EMBEDDING_MODEL") == model_id
        and previous.get(f"{_PREFIX}EMBEDDING_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        == endpoint.rstrip("/")
        and previous.get(f"{_PREFIX}EMBEDDING_DIMENSION") == str(dimension)
    )
    previous_profile = previous.get(f"{_PREFIX}EMBEDDING_PROFILE_ID") if same_vector else None
    profile_id = options.get("embedding_profile_id") or previous_profile or embedding_profile_id(model_id, dimension)
    send_dimensions = options.get("embedding_send_dimensions", True)
    if type(send_dimensions) is not bool:
        raise OpsError("invalid_request")
    headers = _resolve_update_headers(
        next_values,
        capability="embedding",
        protocol=protocol,
        endpoint=endpoint,
        use_env_credential=bool(options.get("embedding_use_env_credential", False)),
        api_key=secrets.get("embedding_api_key"),
        placeholder=placeholder_secrets,
    )
    _pop_case_insensitive(
        next_values,
        {
            f"{_PREFIX}EMBEDDING_MODEL",
            f"{_PREFIX}EMBEDDING_BASE_URL",
            f"{_PREFIX}EMBEDDING_HEADERS",
            f"{_PREFIX}EMBEDDING_DIMENSION",
            f"{_PREFIX}EMBEDDING_PROFILE_ID",
            f"{_PREFIX}EMBEDDING_NORMALIZATION",
            f"{_PREFIX}EMBEDDING_SEND_DIMENSIONS",
        },
    )
    next_values[f"{_PREFIX}EMBEDDING_MODEL"] = model_id
    next_values[f"{_PREFIX}EMBEDDING_BASE_URL"] = endpoint
    next_values[f"{_PREFIX}EMBEDDING_HEADERS"] = json.dumps(headers, ensure_ascii=False, separators=(",", ":"))
    next_values[f"{_PREFIX}EMBEDDING_DIMENSION"] = str(dimension)
    next_values[f"{_PREFIX}EMBEDDING_PROFILE_ID"] = str(profile_id)
    next_values[f"{_PREFIX}EMBEDDING_NORMALIZATION"] = (
        previous.get(f"{_PREFIX}EMBEDDING_NORMALIZATION", "unit") if same_vector else "unit"
    )
    next_values[f"{_PREFIX}EMBEDDING_SEND_DIMENSIONS"] = "true" if send_dimensions else "false"


def apply_model_options(
    values: dict[str, str],
    options: Mapping[str, Any],
    *,
    secrets: Mapping[str, str] | None = None,
    placeholder_secrets: bool = False,
) -> dict[str, str]:
    """Return updated environment dictionary after applying non-secret options and transient secrets."""

    next_values = dict(values)
    secret_map = secrets or {}
    _apply_generation_options(next_values, options, secret_map, placeholder_secrets)
    _apply_embedding_options(next_values, options, secret_map, placeholder_secrets)
    return next_values


def _resolve_update_headers(
    current_values: Mapping[str, str],
    *,
    capability: Literal["generation", "embedding"],
    protocol: str,
    endpoint: str,
    use_env_credential: bool,
    api_key: str | None,
    placeholder: bool,
) -> dict[str, str]:
    if api_key is not None:
        return build_role_headers(protocol, api_key)
    if use_env_credential:
        current_summary = summarize_model_configuration(current_values)
        current_endpoint = current_summary[capability]["endpoint"]
        if isinstance(current_endpoint, str) and current_endpoint.rstrip("/") == endpoint.rstrip("/"):
            existing = resolve_headers_from_env(current_values, capability=capability, protocol=protocol)
            if existing:
                return existing
        raise OpsError("credential_missing")
    if placeholder:
        return build_role_headers(protocol, "placeholder-for-preflight-validation")
    raise OpsError("credential_missing")


def check_model_endpoint(
    request: Mapping[str, Any],
    *,
    current_values: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Verify endpoint reachability, credentials, model listing, and optional capability execution."""

    capability = validate_capability(request.get("capability"))
    protocol = validate_protocol(request.get("protocol", "openai_chat"), capability=capability)
    endpoint = normalize_endpoint(request.get("endpoint"))
    model_raw = request.get("model")
    model_name = None if model_raw is None else validate_model_name(model_raw)
    dimension = request.get("dimension")
    if dimension is not None and (type(dimension) is not int or dimension < 1):
        raise OpsError("invalid_request")
    use_env_credential = bool(request.get("use_env_credential", False))
    secrets = request.get("secrets") or {}
    if not isinstance(secrets, dict):
        raise OpsError("invalid_request")

    api_key_raw = secrets.get("api_key")
    headers: dict[str, str]
    if api_key_raw is not None:
        headers = build_role_headers(protocol, validate_secret_value(api_key_raw))
    elif use_env_credential and current_values is not None:
        current_summary = summarize_model_configuration(current_values)
        current_endpoint = current_summary[capability]["endpoint"]
        if not isinstance(current_endpoint, str) or current_endpoint.rstrip("/") != endpoint.rstrip("/"):
            raise OpsError("credential_missing")
        resolved = resolve_headers_from_env(current_values, capability=capability, protocol=protocol)
        if not resolved:
            raise OpsError("credential_missing")
        headers = resolved
    else:
        raise OpsError("credential_missing")

    return asyncio.run(
        _check_async(
            capability=capability,
            protocol=protocol,
            endpoint=endpoint,
            headers=headers,
            model_name=model_name,
            dimension=dimension,
        )
    )


async def _check_async(
    *,
    capability: Literal["generation", "embedding"],
    protocol: str,
    endpoint: str,
    headers: dict[str, str],
    model_name: str | None,
    dimension: int | None,
) -> dict[str, Any]:
    models, listing_supported = await _probe_models_endpoint(protocol=protocol, endpoint=endpoint, headers=headers)
    if capability == "embedding" and models:
        # Prefer likely embedding models at the front without hiding custom model identifiers.
        embedding_like = [m for m in models if any(tok in m.lower() for tok in ("embed", "bge", "e5", "gte"))]
        other = [m for m in models if m not in embedding_like]
        models = [*embedding_like, *other]

    if model_name is None:
        return {
            "available_models": models,
            "models_listing_supported": listing_supported,
            "model_validated": False,
            "detected_dimension": None,
            "send_dimensions": None,
        }

    if capability == "generation":
        await _probe_generation_model(protocol=protocol, endpoint=endpoint, headers=headers, model_name=model_name)
        return {
            "available_models": models,
            "models_listing_supported": listing_supported,
            "model_validated": True,
            "detected_dimension": None,
            "send_dimensions": None,
        }

    detected_dim, send_dimensions = await _probe_embedding_model(
        protocol=protocol, endpoint=endpoint, headers=headers, model_name=model_name, expected_dimension=dimension
    )
    return {
        "available_models": models,
        "models_listing_supported": listing_supported,
        "model_validated": True,
        "detected_dimension": detected_dim,
        "send_dimensions": send_dimensions,
    }


def _parse_models_payload(response: httpx2.Response) -> tuple[list[str], bool]:
    if len(response.content) > _MAX_RESPONSE_BYTES:
        raise OpsError("response_too_large")
    try:
        payload = response.json()
    except ValueError:
        return [], False
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return [], False
    models: list[str] = []
    seen: set[str] = set()
    for item in data:
        model_id = item.get("id") if isinstance(item, dict) else None
        if (
            isinstance(model_id, str)
            and 0 < len(model_id) <= 256
            and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in model_id)
            and model_id not in seen
        ):
            seen.add(model_id)
            models.append(model_id)
            if len(models) >= _MAX_MODELS_RETURNED:
                break
    return models, True


async def _probe_models_endpoint(
    *,
    protocol: str,
    endpoint: str,
    headers: Mapping[str, str],
) -> tuple[list[str], bool]:
    request_headers = {"Accept": "application/json", **headers}
    if protocol == "anthropic":
        models_url = f"{endpoint}/models" if endpoint.endswith("/v1") else f"{endpoint}/v1/models"
        request_headers.setdefault("anthropic-version", "2023-06-01")
    else:
        models_url = f"{endpoint}/models"

    async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=_PROBE_TIMEOUT_SECONDS) as client:
        try:
            response = await client.get(models_url, headers=request_headers)
        except httpx2.TimeoutException as error:
            raise OpsError("endpoint_timeout") from error
        except (httpx2.RequestError, OSError) as error:
            raise OpsError("endpoint_unreachable") from error

    status = response.status_code
    if status in {404, 405, 501}:
        return [], False
    if status != 200:
        raise _map_http_status(status, for_model=False)
    return _parse_models_payload(response)


async def _probe_generation_model(
    *,
    protocol: str,
    endpoint: str,
    headers: Mapping[str, str],
    model_name: str,
) -> None:
    from pydantic_ai.exceptions import (
        ConcurrencyLimitExceeded,
        ModelAPIError,
        ModelHTTPError,
        UnexpectedModelBehavior,
        UsageLimitExceeded,
        UserError,
    )
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.settings import ModelSettings

    from powercontext.builtin.runtime.composition import _open_pydantic_ai_model

    model_id = prefixed_model_id(protocol, model_name, capability="generation")
    secret_headers = {name: SecretStr(val) for name, val in headers.items()}
    base_url = AnyHttpUrl(endpoint)
    try:
        async with AsyncExitStack() as resources:
            provider_model, _ = await _open_pydantic_ai_model(
                model_id,
                base_url=base_url,
                headers=secret_headers,
                resources=resources,
                instrumentation=None,
                disable_provider_retries=True,
                streaming="disabled",
                protection=None,
            )
            response = await asyncio.wait_for(
                provider_model.request(
                    [ModelRequest(parts=[UserPromptPart("Reply with ok.")])],
                    ModelSettings(max_tokens=16),
                    ModelRequestParameters(),
                ),
                timeout=_PROBE_TIMEOUT_SECONDS,
            )
    except (TimeoutError, httpx2.TimeoutException) as error:
        raise OpsError("endpoint_timeout") from error
    except ModelHTTPError as error:
        raise _map_http_status(error.status_code, for_model=True) from error
    except ConcurrencyLimitExceeded as error:
        raise OpsError("rate_limited") from error
    except (ModelAPIError, OSError) as error:
        raise OpsError("endpoint_unreachable") from error
    except (UnexpectedModelBehavior, UsageLimitExceeded, UserError, ValueError) as error:
        raise OpsError("model_unsupported") from error

    parts = getattr(response, "parts", None)
    if not isinstance(parts, (list, tuple)) or not parts:
        raise OpsError("model_unsupported")


async def _invoke_embed_probe(
    run_embed: Any,
    *,
    dimension_arg: int | None,
) -> Sequence[Sequence[int | float]]:
    from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior, UserError

    try:
        return await run_embed(dimension_arg=dimension_arg)
    except (TimeoutError, httpx2.TimeoutException) as error:
        raise OpsError("endpoint_timeout") from error
    except ModelHTTPError:
        raise
    except (ModelAPIError, OSError) as error:
        raise OpsError("endpoint_unreachable") from error
    except (UnexpectedModelBehavior, UserError, ValueError) as error:
        raise OpsError("model_unsupported") from error


async def _run_embedding_with_fallback(
    run_embed: Any,
    expected_dimension: int | None,
) -> tuple[int, bool]:
    from pydantic_ai.exceptions import ModelHTTPError

    if expected_dimension is not None:
        try:
            vectors = await _invoke_embed_probe(run_embed, dimension_arg=expected_dimension)
            return _validate_embedding_vectors(vectors, expected_dimension), True
        except ModelHTTPError as error:
            if error.status_code not in {400, 422}:
                raise _map_http_status(error.status_code, for_model=True) from error
            try:
                vectors = await _invoke_embed_probe(run_embed, dimension_arg=None)
            except ModelHTTPError as retry_error:
                raise _map_http_status(retry_error.status_code, for_model=True) from retry_error
            return _validate_embedding_vectors(vectors, expected_dimension), False

    try:
        vectors = await _invoke_embed_probe(run_embed, dimension_arg=None)
    except ModelHTTPError as error:
        raise _map_http_status(error.status_code, for_model=True) from error
    detected = _validate_embedding_vectors(vectors, None)
    # Verify whether the provider also accepts explicit `dimensions` before persisting send_dimensions=True.
    try:
        vectors_with_dim = await _invoke_embed_probe(run_embed, dimension_arg=detected)
    except ModelHTTPError as error:
        if error.status_code in {400, 422}:
            return detected, False
        raise _map_http_status(error.status_code, for_model=True) from error
    return _validate_embedding_vectors(vectors_with_dim, detected), True


async def _probe_embedding_model(
    *,
    protocol: str,
    endpoint: str,
    headers: Mapping[str, str],
    model_name: str,
    expected_dimension: int | None,
) -> tuple[int, bool]:
    from pydantic_ai import Embedder
    from pydantic_ai.embeddings import EmbeddingSettings, infer_embedding_model
    from pydantic_ai.providers import Provider

    from powercontext.builtin.inference.minimax import is_minimax_embedding
    from powercontext.builtin.runtime.composition import _provider_factory

    model_id = prefixed_model_id(protocol, model_name, capability="embedding")
    secret_headers = {name: SecretStr(val) for name, val in headers.items()}
    base_url = AnyHttpUrl(endpoint)

    if is_minimax_embedding(endpoint, model_id):
        from powercontext.builtin.artifacts.memory import EmbeddingProfile
        from powercontext.builtin.inference.minimax import MiniMaxEmbeddingModel, _embedding_model_name

        probe_dim = expected_dimension or 1536
        model = MiniMaxEmbeddingModel(
            base_url=endpoint,
            model=_embedding_model_name(model_id),
            headers=dict(headers),
            profile=EmbeddingProfile(profile_id="probe", model=model_id, dimension=probe_dim, normalization="unit"),
            timeout_seconds=_PROBE_TIMEOUT_SECONDS,
        )
        try:
            result = await asyncio.wait_for(
                model.embed(("PowerContext capability verification",)), timeout=_PROBE_TIMEOUT_SECONDS
            )
        except TimeoutError as error:
            raise OpsError("endpoint_timeout") from error
        except OSError as error:
            raise OpsError("endpoint_unreachable") from error
        except Exception as error:
            raise OpsError("model_unsupported") from error
        finally:
            await model.aclose()
        return _validate_embedding_vectors(result.vectors, expected_dimension), True

    async def run_embed(*, dimension_arg: int | None) -> Sequence[Sequence[int | float]]:
        async with AsyncExitStack() as resources:
            providers: list[Provider[Any]] = []
            create_provider = _provider_factory(
                base_url,
                secret_headers,
                workload="embedding",
                resources=resources,
                disable_retries=True,
                protection=None,
            )

            def factory(name: str) -> Provider[Any]:
                provider = create_provider(name)
                providers.append(provider)
                return provider

            embed_model = infer_embedding_model(model_id, provider_factory=factory)
            for provider in providers:
                await resources.enter_async_context(provider)
            settings = cast(EmbeddingSettings, {"dimensions": dimension_arg}) if dimension_arg is not None else None
            embedder = Embedder(embed_model, settings=settings, instrument=False)
            result = await asyncio.wait_for(
                embedder.embed_query("PowerContext capability verification"),
                timeout=_PROBE_TIMEOUT_SECONDS,
            )
            return result.embeddings

    return await _run_embedding_with_fallback(run_embed, expected_dimension)


def _validate_embedding_vectors(vectors: Any, expected_dimension: int | None) -> int:
    if not isinstance(vectors, (list, tuple)) or len(vectors) != 1:
        raise OpsError("model_unsupported")
    vector = vectors[0]
    if not isinstance(vector, (list, tuple)) or not vector:
        raise OpsError("model_unsupported")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in vector):
        raise OpsError("model_unsupported")
    if not any(abs(float(v)) > 0.0 for v in vector):
        raise OpsError("model_unsupported")
    dimension = len(vector)
    if expected_dimension is not None and dimension != expected_dimension:
        raise OpsError("embedding_dimension_mismatch")
    return dimension


def _map_http_status(status_code: int, *, for_model: bool) -> OpsError:
    if status_code in {401, 403}:
        return OpsError("credential_rejected")
    if status_code == 429:
        return OpsError("rate_limited")
    if status_code in {408, 504}:
        return OpsError("endpoint_timeout")
    if status_code >= 500:
        return OpsError("provider_unavailable")
    if for_model and status_code in {400, 404, 422}:
        return OpsError("model_unsupported")
    return OpsError("endpoint_unreachable")


__all__ = [
    "CAPABILITIES",
    "MODEL_PROTOCOLS",
    "STAGING_FILENAME",
    "apply_model_options",
    "build_role_headers",
    "check_model_endpoint",
    "clear_staged_capability",
    "embedding_profile_id",
    "normalize_endpoint",
    "prefixed_model_id",
    "read_agent_model_staging",
    "resolve_headers_from_env",
    "strip_known_prefix",
    "summarize_model_configuration",
    "validate_capability",
    "validate_model_name",
    "validate_protocol",
    "validate_secret_value",
]
