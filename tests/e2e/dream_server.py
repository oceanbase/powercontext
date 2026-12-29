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


"""Exercise Dream over HTTP with a spawned Server, its workers and a local Responses endpoint."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from threading import Event
from typing import Any

from fastapi import FastAPI

from tests.e2e.plugin_server import running_server, wait_for
from tests.e2e.zcode_acceptance.runner import serve

DREAM_HEADERS = {"X-PowerContext-Dream-Contract": "2"}


class DreamModel:
    def __init__(self):
        self.skill_inputs = []
        self.started = Event()
        self.resume = Event()
        self.resume.set()

    def respond(self, body: dict[str, Any]):
        plan = {"outcome": "no_change", "reason": "The preference is already current.", "evidence_ids": []}
        if "derive_skill" in json.dumps(body["input"]):
            evidence = json.loads(body["input"][-1]["content"])["evidence"]["evidence"]
            self.skill_inputs.append(evidence)
            usable = [item for item in evidence if item["kind"] == "experience"]
            if usable:
                plan = {
                    "outcome": "proposed",
                    "reason": "The replay supports a bounded rule.",
                    "intent": "derive",
                    "proposal": {
                        "name": "retry-writes",
                        "description": "Retry writes without duplicates.",
                        "instructions": "Reuse the original request key.",
                        "validation": ["Verify the write committed once."],
                    },
                    "evidence_ids": [item["evidence_id"] for item in usable],
                }
        elif "revise_memory" in json.dumps(body["input"]):
            self.started.set()
            assert self.resume.wait(timeout=60)
            evidence = json.loads(body["input"][-1]["content"])["evidence"]["evidence"]
            if any(item["kind"] == "source" for item in evidence):
                plan = {
                    "outcome": "proposed",
                    "reason": "The source corrects a preference.",
                    "intent": "correct",
                    "proposal": {"kind": "preference", "text": "Use verbose SQL queries."},
                    "evidence_ids": [item["evidence_id"] for item in evidence],
                }
        return structured_response(body["model"], plan)


def structured_response(model: str, output: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1800000000,
        "status": "completed",
        "model": model,
        "output": [
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": json.dumps(output), "annotations": []}],
            }
        ],
        "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    }


@asynccontextmanager
async def dream_server(
    directory,
    *,
    identities=None,
    worker=None,
    personal=False,
    schedule=False,
    busy_timeout_ms=None,
    public_cli=False,
    family="memory",
):
    model = DreamModel()
    app = FastAPI()
    app.post("/v1/responses")(model.respond)
    with serve(app) as url:
        env = {
            "POWERCONTEXT_SERVER_RUNTIME": json.dumps({
                "artifact_processing_families": [family],
                "memory_schedule_seconds": 1 if schedule else None,
                "worker_reuse": schedule,
            }),
            "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
                "generation_model": "openai:gpt-4o-mini",
                "generation_base_url": f"{url}/v1",
                "generation_api_key": "test-key",
            }),
        }
        if busy_timeout_ms is not None:
            env["POWERCONTEXT_SERVER_DATABASE"] = json.dumps({
                "kind": "sqlite",
                "url": f"sqlite+aiosqlite:///{directory / 'server.db'}",
                "busy_timeout_ms": busy_timeout_ms,
            })
        if personal:
            env.update({
                "POWERCONTEXT_SERVER_AUTH_ENABLED": "false",
                "POWERCONTEXT_SERVER_AUTH_TOKEN": None,
                "POWERCONTEXT_SERVER_ACCESS_MODE": "disabled",
            })
        if worker:
            env["POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID"] = worker
        async with running_server(directory, extra_env=env, identities=identities, public_cli=public_cli) as client:
            if personal:
                client.headers.pop("Authorization")
            client.headers.update(DREAM_HEADERS)
            try:
                yield client, model
            finally:
                model.resume.set()


async def submit_revision(client, scope, actor, *, key="revise", correction=False):
    memory = await client.post(
        "/v1/memory/remember",
        headers=actor,
        json={
            "scope_id": scope,
            "kind": "preference",
            "text": "Prefer concise SQL queries.",
        },
    )
    assert memory.status_code == 200, memory.text
    target = memory.json()["records"][0]["artifact"]
    sources = []
    if correction:
        source = {"scope_id": scope, "source_id": "correction", "content": "Use verbose SQL queries."}
        response = await client.post("/v1/sources/content", headers=actor, json=source)
        assert response.status_code == 202, response.text
        sources.append({"source_type": "content", "source_id": source["source_id"]})
    payload = {
        "operation": "revise_memory",
        "target": target,
        "sources": sources,
        "artifacts": [target],
        "idempotency_key": key,
    }
    accepted = await client.post(f"/v1/scopes/{scope}/dream", headers=actor, json=payload)
    assert accepted.status_code == 202, accepted.text
    return accepted.json()["run_id"], payload


async def dream_result(client, scope, actor, run_id):
    async def read():
        result = await client.get(f"/v1/scopes/{scope}/dream/{run_id}", headers=actor)
        assert result.status_code == 200, result.text
        return result.json()

    return await wait_for(read, lambda run: run["status"] in {"succeeded", "failed"})
