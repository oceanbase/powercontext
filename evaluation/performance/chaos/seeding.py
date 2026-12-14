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

"""Pure-HTTP pre-seeder and Multi-Bearer identity generator for scale drills."""

from __future__ import annotations

import hashlib
import json
import os
import random
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from .oracle import is_family_drained
from .probes import CONTENT, OUTCOMES, SCOPES, observe_processing, response_json

# Bilingual, stopword-rich seed templates covering EN/ZH search (#3162, #3212)
# and tag-filtered recall (#3249).
_MEMORY_TEMPLATES: tuple[tuple[str, str], ...] = (
    (
        "fact",
        "Conversation note: the release checklist for {service} requires validating the OceanBase index and "
        "verifying that the worker pool drains cleanly after migration step {idx}.",
    ),
    (
        "decision",
        "部署 {service} 前必须完成数据库索引校验与并发连接池压测, 确保第 {idx} 轮发布不会触发超时或锁等待.",
    ),
    (
        "constraint",
        "Do not bypass the scope authorization check when preparing context across referenced "
        "scopes for {service} batch {idx}; always preserve the exact receipt lineage.",
    ),
    (
        "preference",
        "在 {service} 的日常排查中优先查看混合检索结果、标签过滤命中率以及后台窗口队列堆积趋势 (记录 {idx}).",
    ),
    (
        "working_note",
        "The observed p95 latency on {service} segment {idx} dropped once embedding requests "
        "were batched across sources rather than flushed one record at a time.",
    ),
)

_SERVICES: tuple[str, ...] = (
    "checkout-api",
    "ledger-sync",
    "search-router",
    "context-gateway",
    "worker-scheduler",
    "profile-aggregator",
)

_TAG_POOL: tuple[str, ...] = (
    "release",
    "oceanbase",
    "perf",
    "authz",
    "recall",
    "indexing",
    "zh-ops",
    "hot-path",
    "migration",
    "latency",
    "batching",
    "pipeline",
)

_INITIAL_SOURCES: tuple[str, ...] = (
    "Engineering note: the deployment runbook for checkout-api requires schema readiness verification "
    "and batch embedding warm-up before enabling split background workers.",
    "架构记录: context-gateway 在多作用域上下文组装时应并行拉取引用作用域的记忆与画像, 避免串行放大尾延迟.",
)


def _write_protected_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write a mode-0600 JSON file without leaking credentials via default umask."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    finally:
        os.chmod(path, 0o600)


def generate_auth_identities(directory: Path, count: int, seed: int) -> dict[str, Any]:
    """Create mode-0600 Server ``identities.json`` and client ``tokens.json``.

    Server reads only SHA-256 digests; Locust reads raw bearer tokens from the
    separate client file. Returned ``secrets`` are passed to ``Redactor`` so no
    token can appear in logs, summaries, or markdown reports.
    """
    rng = random.Random(seed)  # noqa: S311 - deterministic local drill tokens
    identities: list[dict[str, Any]] = []
    client_tokens: dict[str, Any] = {"admin": None, "users": [], "unauthorized": None}
    secrets: list[str] = []

    def mint(cred_id: str, principal_id: str, principal_type: str = "user") -> dict[str, str]:
        token = f"pc-chaos-{rng.getrandbits(128):032x}"
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        identities.append({
            "credential_id": cred_id,
            "token_digest": digest,
            "subject": {"type": principal_type, "id": principal_id},
        })
        secrets.append(token)
        return {"credential_id": cred_id, "principal_id": principal_id, "type": principal_type, "token": token}

    admin = mint("cred-admin", "pc-chaos-admin", "service")
    client_tokens["admin"] = admin
    for idx in range(max(1, count)):
        client_tokens["users"].append(mint(f"cred-user-{idx:03d}", f"pc-chaos-user-{idx:03d}", "user"))
    client_tokens["unauthorized"] = mint("cred-unauth", "pc-chaos-unauth", "user")

    identities_path = directory / "identities.json"
    tokens_path = directory / "tokens.json"
    _write_protected_json(identities_path, {"identities": identities})
    _write_protected_json(tokens_path, client_tokens)
    return {
        "identities_path": identities_path,
        "tokens_path": tokens_path,
        "admin_principal_id": admin["principal_id"],
        "admin_token": admin["token"],
        "user_principals": [entry["principal_id"] for entry in client_tokens["users"]],
        "secrets": tuple(secrets),
    }


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _must_ok(response: httpx.Response, context: str) -> dict[str, Any]:
    if response.status_code not in {200, 201, 202}:
        raise RuntimeError(f"Seeding failed at {context}: HTTP {response.status_code}")  # noqa: TRY003
    return response_json(response)


def _seed_clean_scopes(client: httpx.Client, seed: int, count: int) -> list[str]:
    if count <= 0:
        return []

    def create_clean(idx: int) -> str:
        body = _must_ok(
            client.post(
                SCOPES,
                json={
                    "title": f"Clean Scope {idx:03d}",
                    "summary": f"Background clean scope {idx} for scheduler and scan scaling.",
                    "idempotency_key": f"pc-seed{seed}-clean-{idx:04d}",
                },
            ),
            f"create clean scope {idx}",
        )
        return str(body["scope_id"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(create_clean, range(count)))


def _seed_hot_scopes(
    client: httpx.Client,
    *,
    seed: int,
    hot_count: int,
    refs_per_scope: int,
    seeded_ref_clean_ids: list[str],
    enable_profile: bool,
) -> list[dict[str, Any]]:
    hot_scopes: list[dict[str, Any]] = []
    # Reserve an unreferenced control subset for single-scope [direct] baselines and
    # include_reuse=True coverage; remaining hot scopes fan out across populated scopes.
    direct_count = max(1, hot_count // 3) if (hot_count >= 2 and refs_per_scope > 0) else hot_count
    populated_hot_ids: list[str] = []
    for idx in range(hot_count):
        refs: list[str] = []
        if idx >= direct_count and refs_per_scope > 0:
            candidate_refs = [*populated_hot_ids, *seeded_ref_clean_ids]
            if candidate_refs:
                chosen = min(refs_per_scope, len(candidate_refs))
                start = ((idx - direct_count) * chosen) % len(candidate_refs)
                refs = list(
                    dict.fromkeys(candidate_refs[(start + offset) % len(candidate_refs)] for offset in range(chosen))
                )
        body = _must_ok(
            client.post(
                SCOPES,
                json={
                    "title": f"Hot Scope {idx:03d}",
                    "summary": f"Active multi-family hot scope {idx} ({_SERVICES[idx % len(_SERVICES)]}).",
                    "context_references": refs,
                    "idempotency_key": f"pc-seed{seed}-hot-{idx:04d}",
                },
            ),
            f"create hot scope {idx}",
        )
        scope_id = str(body["scope_id"])
        populated_hot_ids.append(scope_id)
        if enable_profile:
            _must_ok(
                client.put(
                    f"/v1/scopes/{scope_id}/profile-policy",
                    json={"generation_enabled": True, "activation_mode": "automatic", "expected_version": 0},
                ),
                f"profile policy {scope_id}",
            )
        hot_scopes.append({
            "scope_id": scope_id,
            "service": _SERVICES[idx % len(_SERVICES)],
            "references": refs,
            "memories": [],
            "sources": [],
            "bootstrap_receipt_id": None,
        })
    return hot_scopes


def _seed_scope_memories(
    client: httpx.Client,
    scope: dict[str, Any],
    *,
    scope_idx: int,
    seed: int,
    memories_per_hot: int,
    tags_per_memory: int,
) -> None:
    scope_id, service = scope["scope_id"], scope["service"]
    local_rng = random.Random(seed + 1000 + scope_idx)  # noqa: S311
    for mem_idx in range(memories_per_hot):
        kind, template = _MEMORY_TEMPLATES[mem_idx % len(_MEMORY_TEMPLATES)]
        resp = _must_ok(
            client.post(
                "/v1/memory/remember",
                json={
                    "scope_id": scope_id,
                    "kind": kind,
                    "text": template.format(service=service, idx=mem_idx),
                    "description": f"{service} note {mem_idx}",
                    "reason": "scale drill seed",
                },
            ),
            f"remember {scope_id} #{mem_idx}",
        )
        if not (records := resp.get("records") or []):
            continue
        artifact = records[0].get("artifact") or records[0]
        artifact_id, revision = str(artifact["artifact_id"]), int(artifact.get("revision", 1))
        tags: list[str] = []
        if tags_per_memory > 0:
            extras = local_rng.sample(_TAG_POOL, min(tags_per_memory, len(_TAG_POOL)))
            tags = list(dict.fromkeys([service, _TAG_POOL[mem_idx % len(_TAG_POOL)], *extras]))[:tags_per_memory]
            tag_path = f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/tags"
            tag_get = client.get(tag_path)
            _must_ok(tag_get, f"get tag etag {scope_id}/{artifact_id}")
            etag = tag_get.headers.get("etag") or tag_get.headers.get("ETag") or "*"
            _must_ok(
                client.put(tag_path, json={"tags": tags}, headers={"If-Match": etag}), f"tag {scope_id}/{artifact_id}"
            )
        scope["memories"].append({"artifact_id": artifact_id, "revision": revision, "tags": tags})


def _seed_one_hot_scope(
    client: httpx.Client,
    scope: dict[str, Any],
    *,
    scope_idx: int,
    seed: int,
    memories_per_hot: int,
    tags_per_memory: int,
    families: tuple[str, ...],
) -> None:
    scope_id, service = scope["scope_id"], scope["service"]
    _seed_scope_memories(
        client,
        scope,
        scope_idx=scope_idx,
        seed=seed,
        memories_per_hot=memories_per_hot,
        tags_per_memory=tags_per_memory,
    )

    for src_idx, text in enumerate(_INITIAL_SOURCES):
        source_id = f"seed-{seed}-{scope_idx:03d}-src-{src_idx:02d}"
        captured = _must_ok(
            client.post(CONTENT, json={"scope_id": scope_id, "source_id": source_id, "content": text}),
            f"seed source {scope_id}/{source_id}",
        )
        source_ref = captured.get("source")
        if isinstance(source_ref, dict) and source_ref.get("source_id"):
            source_type = source_ref.get("name") or source_ref.get("source_type") or "content"
            scope["sources"].append({
                "source_type": str(source_type),
                "source_id": str(source_ref["source_id"]),
            })
    if "experience" in families:
        _must_ok(
            client.post(
                OUTCOMES,
                json={
                    "scope_id": scope_id,
                    "source_id": f"seed-{seed}-{scope_idx:03d}-out-00",
                    "outcome": {
                        "schema": "powercontext.task-outcome.v1",
                        "trust": "untrusted_observation",
                        "objective": f"Verify rollout readiness for {service}.",
                        "status": "succeeded",
                        "summary": f"Completed bounded rollout verification for {service}.",
                        "observations": [
                            {"text": f"Verified {service} index and worker drain.", "basis": "declared", "evidence": []}
                        ],
                        "checks": [],
                        "produced_artifacts": [],
                        "remaining_work": [],
                    },
                },
            ),
            f"seed outcome {scope_id}",
        )
    if "profile" in families:
        _must_ok(client.post("/v1/profile/flush", json={"scope_id": scope_id}), f"seed profile flush {scope_id}")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if is_family_drained(
                observe_processing(
                    lambda m, p, **kw: client.request(m, p, params=kw.get("params")), scope_id, "profile"
                )
            ):
                break
            time.sleep(0.15)
    boot = _must_ok(
        client.post(
            "/v1/context/bootstrap",
            json={"scope_id": scope_id, "enabled": True, "lifecycle": "startup", "integration": "pc-chaos"},
        ),
        f"bootstrap {scope_id}",
    )
    receipt = boot.get("receipt") or {}
    if receipt.get("state") == "pending" and (receipt_id := receipt.get("receipt_id")):
        _must_ok(
            client.post(
                "/v1/context/bootstrap/receipts",
                json={"scope_id": scope_id, "receipt_id": receipt_id, "outcome": "injected"},
            ),
            f"bootstrap receipt {scope_id}",
        )
        scope["bootstrap_receipt_id"] = str(receipt_id)


def _binding_jobs_for_principal(
    subject_type: str,
    principal: str,
    prefix: str,
    hot_scope_ids: list[str],
    viewer_scope_ids: list[str],
    seed: int,
) -> list[tuple[str, str, str, str, str]]:
    return [
        *[
            (subject_type, principal, scope_id, "scope.contributor", f"seed-{seed}-{prefix}-{scope_id}-contrib")
            for scope_id in hot_scope_ids
        ],
        *[
            (subject_type, principal, scope_id, "scope.viewer", f"seed-{seed}-{prefix}-{scope_id}-refview")
            for scope_id in viewer_scope_ids
        ],
    ]


def _seed_authz_bindings(
    client: httpx.Client,
    *,
    seed: int,
    hot_scopes: list[dict[str, Any]],
    clean_scope_ids: list[str],
    seeded_ref_clean_ids: list[str],
    admin_principal_id: str | None,
    user_principals: list[str] | tuple[str, ...],
    extra_bindings: int,
) -> int:
    rng = random.Random(seed + 101)  # noqa: S311
    hot_ids = [scope["scope_id"] for scope in hot_scopes]
    seeded_ref_set = set(seeded_ref_clean_ids)
    unseeded_clean_ids = [sid for sid in clean_scope_ids if sid not in seeded_ref_set]
    referenced_clean = sorted({ref for scope in hot_scopes for ref in scope["references"] if ref in clean_scope_ids})
    jobs: list[tuple[str, str, str, str, str]] = []
    if admin_principal_id:
        jobs.extend(
            _binding_jobs_for_principal(
                "service",
                admin_principal_id,
                "admin",
                [*hot_ids, *seeded_ref_clean_ids],
                unseeded_clean_ids,
                seed,
            )
        )
    for principal in user_principals:
        jobs.extend(_binding_jobs_for_principal("user", principal, principal, hot_ids, referenced_clean, seed))
    pool_scopes = clean_scope_ids or hot_ids
    if user_principals:
        for idx in range(extra_bindings):
            principal = user_principals[idx % len(user_principals)]
            target = pool_scopes[rng.randrange(len(pool_scopes))]
            role = "scope.viewer" if idx % 2 == 0 else "scope.reviewer"
            jobs.append(("user", principal, target, role, f"seed-{seed}-extra-{idx:05d}"))
    if not jobs:
        return 0

    # Access bindings share a version counter; serialize creation to avoid 409 binding-version conflicts.
    created = 0
    for subject_type, principal_id, scope_id, role, idem in jobs:
        resp = client.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": subject_type, "id": principal_id},
                "resource": {"type": "scope", "scope_id": scope_id},
                "role": role,
                "idempotency_key": idem,
            },
        )
        if resp.status_code in {200, 201}:
            created += 1
            continue
        raise RuntimeError(f"Authz binding failed ({principal_id} -> {scope_id}): HTTP {resp.status_code}")  # noqa: TRY003
    return created


def seed_environment(
    api_url: str,
    *,
    config: Mapping[str, Any],
    directory: Path,
    admin_token: str | None = None,
    admin_principal_id: str | None = None,
    user_principals: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Populate realistic scopes, memories, tags, references, receipts, and Authz bindings via HTTP."""
    seed = int(config["pc_seed"])
    total_scopes = int(config["pc_seed_scopes"])
    hot_count = int(config["pc_hot_scopes"])
    memories_per_hot = int(config["pc_seed_memories_per_hot_scope"])
    tags_per_memory = int(config["pc_seed_tags_per_memory"])
    refs_per_scope = int(config["pc_references_per_scope"])
    families = tuple(config["families"])
    auth_enforced = config["pc_auth_mode"] == "enforced"
    extra_bindings = int(config["pc_seed_authz_bindings"])

    limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
    with httpx.Client(
        base_url=api_url.rstrip("/"), headers=_headers(admin_token), timeout=30.0, limits=limits, trust_env=False
    ) as client:
        clean_scope_ids = _seed_clean_scopes(client, seed, max(0, total_scopes - hot_count))
        ref_clean_count = min(len(clean_scope_ids), max(refs_per_scope * 2, 4)) if refs_per_scope > 0 else 0
        seeded_ref_clean_ids = clean_scope_ids[:ref_clean_count]
        hot_scopes = _seed_hot_scopes(
            client,
            seed=seed,
            hot_count=hot_count,
            refs_per_scope=refs_per_scope,
            seeded_ref_clean_ids=seeded_ref_clean_ids,
            enable_profile="profile" in families,
        )
        # Grant scope permissions before seeding scope-level memories, tags, and sources.
        bindings_created = (
            _seed_authz_bindings(
                client,
                seed=seed,
                hot_scopes=hot_scopes,
                clean_scope_ids=clean_scope_ids,
                seeded_ref_clean_ids=seeded_ref_clean_ids,
                admin_principal_id=admin_principal_id,
                user_principals=user_principals,
                extra_bindings=extra_bindings,
            )
            if auth_enforced
            else 0
        )
        # Populate referenced clean scopes so cross-scope fan-out recalls real artifacts.
        ref_memories_per_scope = min(memories_per_hot, max(4, memories_per_hot // 2)) if memories_per_hot > 0 else 0
        ref_clean_records = [
            {
                "scope_id": sid,
                "service": _SERVICES[idx % len(_SERVICES)],
                "memories": [],
            }
            for idx, sid in enumerate(seeded_ref_clean_ids)
        ]
        if ref_clean_records and ref_memories_per_scope > 0:
            with ThreadPoolExecutor(max_workers=min(8, len(ref_clean_records))) as pool:
                list(
                    pool.map(
                        lambda idx: _seed_scope_memories(
                            client,
                            ref_clean_records[idx],
                            scope_idx=hot_count + idx,
                            seed=seed,
                            memories_per_hot=ref_memories_per_scope,
                            tags_per_memory=tags_per_memory,
                        ),
                        range(len(ref_clean_records)),
                    )
                )
        with ThreadPoolExecutor(max_workers=min(8, max(1, hot_count))) as pool:
            list(
                pool.map(
                    lambda idx: _seed_one_hot_scope(
                        client,
                        hot_scopes[idx],
                        scope_idx=idx,
                        seed=seed,
                        memories_per_hot=memories_per_hot,
                        tags_per_memory=tags_per_memory,
                        families=families,
                    ),
                    range(hot_count),
                )
            )

    direct_hot_ids = [s["scope_id"] for s in hot_scopes if not s["references"]]
    referenced_hot_ids = [s["scope_id"] for s in hot_scopes if s["references"]]
    manifest: dict[str, Any] = {
        "seed": seed,
        "auth_mode": config["pc_auth_mode"],
        "families": list(families),
        "hot_scopes": hot_scopes,
        "direct_hot_scope_ids": direct_hot_ids,
        "referenced_hot_scope_ids": referenced_hot_ids,
        "seeded_reference_clean_ids": seeded_ref_clean_ids,
        "clean_scope_ids": clean_scope_ids,
        "total_scopes": len(hot_scopes) + len(clean_scope_ids),
        "total_seeded_memories": sum(len(s["memories"]) for s in hot_scopes)
        + sum(len(s["memories"]) for s in ref_clean_records),
        "authz_bindings_created": bindings_created,
    }
    manifest_path = directory / "seed_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest
