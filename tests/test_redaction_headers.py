# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0

"""Regression tests for extracting secrets from *_HEADERS container env vars (#3499)."""

from __future__ import annotations

import json

import pytest

from powercontext.redaction import REDACTED, known_secret_values, redact_known_secrets


def test_known_secret_values_extracts_json_header_env_vars(monkeypatch) -> None:
    bearer_key = "ark-1234abcd-5678-90ef-ab12-34567890abcd-a1b2c"
    api_key = "custom-gw-9876543210-zyxwvu"
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_HEADERS",
        json.dumps({"Authorization": f"Bearer {bearer_key}", "X-Request-Id": "public-value"}),
    )
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS",
        json.dumps({"X-Api-Key": api_key}),
    )

    secrets = known_secret_values()
    assert bearer_key in secrets
    assert api_key in secrets
    assert "public-value" not in secrets

    redacted = redact_known_secrets(f"embed={bearer_key} gen={api_key}")
    assert bearer_key not in redacted
    assert api_key not in redacted
    assert REDACTED in redacted


def test_known_secret_values_extracts_otlp_comma_headers(monkeypatch) -> None:
    otlp_token = "otlp-secret-token-1234567890"  # noqa: S105 - synthetic credential
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", f"Authorization=Bearer%20{otlp_token},X-Env=prod")

    secrets = known_secret_values()
    assert otlp_token in secrets
    assert "prod" not in secrets


@pytest.mark.parametrize("name", ["TEST_COOKIES", "TEST_TOKEN_HEADERS"])
def test_known_secret_values_parses_kv_container_for_sensitive_names(monkeypatch, name: str) -> None:
    # Names such as TEST_COOKIES and TEST_TOKEN_HEADERS are themselves
    # sensitive keys, so their values enter the sensitive branch; a plain
    # ``k=v`` container must still yield the individual secret value.
    session_token = "example-synthetic-01"  # noqa: S105 - synthetic credential
    monkeypatch.setenv(name, f"session_token={session_token}")

    secrets = known_secret_values()
    assert session_token in secrets
    # Whole-value redaction is kept alongside the individual value.
    assert f"session_token={session_token}" in secrets

    redacted = redact_known_secrets(f"session_token={session_token} {session_token}")
    assert session_token not in redacted
    assert REDACTED in redacted


def test_known_secret_values_keeps_whole_value_for_sensitive_names(monkeypatch) -> None:
    api_key = "ark-1234abcd-5678-90ef-ab12-34567890abcd-a1b2c"
    monkeypatch.setenv("TEST_PASSWORD", api_key)

    secrets = known_secret_values()
    assert api_key in secrets
    assert redact_known_secrets(f"password={api_key}") == f"password={REDACTED}"
