---
title: Configure models and full memory
description: Understand Generation, Embedding, schedules, and Artifact triggers, then verify model-driven memory processing.
---

# Configure models and full memory

[Quick Start](quickstart.md) uses the wizard to configure full memory. This page explains the API details you need,
which capabilities use models, and the policies and behavior to check after saving configuration.

## Choose model connections

Run `powercontext config init --language en --output .env` and select full memory or individual capabilities.
The wizard asks only for the connections those capabilities require. An API protocol describes a model service's
interface, not which Coding Agent you use.

| Connection | Purpose | Prepare |
| --- | --- | --- |
| Generation | Memory extraction, Topic Memory, Profile, Experience, and Skill generation | Supported protocol, complete base URL, API key, and generation model name |
| Embedding | Semantic retrieval and vector indexing | Embedding endpoint, credentials, model, and a supported output dimension |
| Rerank (optional) | Reorder retrieval candidates | Reuse generation or configure a separate reranking connection as prompted |

Background capabilities share the configured Generation Provider. To use an existing Codex, Claude Code, or other
subscription instead of an API key, see [Use an existing subscription](#use-an-existing-subscription). Basic memory needs no separate Generation API:
an Agent can explicitly save content it has prepared through MCP, but that does not automatically process ordinary Sources.

OpenAI-compatible Chat Completions, OpenAI Responses, and Anthropic-compatible Messages are different protocols.
Choose the interface your model service actually offers. OpenAI-compatible can also describe a third-party service;
it does not require a particular Agent subscription. The wizard does not test credentials, billing limits, model
availability, or remote connectivity. Readiness and actual processing after startup check those conditions.

For example, with the OpenAI provider, the model identifier combines the provider prefix and model name:

```dotenv
OPENAI_API_KEY=<provide this through a protected environment or secret manager>
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4.1-mini
```

The available model still depends on the provider account and region. Other providers use the same
`provider:model-name` form; use a model name supported by that provider instead of copying the OpenAI example.

Embedding can share an endpoint and credentials with Generation, but usually uses a different model.
Its dimension must match an output size the selected model supports. The Embedding Profile ID names that combination
of model, dimension, and vector conventions; it is not another API key. For a new database, you can use the suggested ID.
With existing vectors, preserve their model/Profile/dimension relationship rather than changing it to suppress an error.

## Add generation models to an initialized deployment

If you enable both models for the first time, [prepare vector storage](../operate/vector-backfill.md) before startup.
Keep both models in the same environment file for every step.

A deployment that first started without models keeps its Scopes, Sources, and Memories when you add Generation later.
Adding models only adds Processing capabilities; nothing the deployment already owns is withdrawn. On SQLite and
embedded seekDB one process owns the whole database, so the Server records the new capabilities at its next start.
If you add Generation alone, start the Server directly. That start runs the registered Processing
configuration switch: it fences the Lease that an earlier process left behind and records the same evidence as the
offline switch below. SQLite takes its backup first; embedded seekDB has no recovery point for this step. If the start
is interrupted, the next start with the same configuration resumes the switch. Before it records anything, the start
composes the configured runtime and checks the identity its Workers need. A configuration the Server could not start
with, such as a Family name it does not register or a schedule without its model, is refused and leaves the
declaration and the journal as they were, so the settings that worked start again. A deployment that stays model-free
keeps its recorded declaration unchanged.

Every other change keeps the offline switch: withdrawing a capability, such as removing a model, changing the
Supervisor mode or the bindings, and any change on OceanBase, where one instance cannot prove that the others have
stopped. Back up the database and stop the old Server, Workers, and writes. Then run `plan`, `apply` and `verify` in
that order. Every step must load the new configuration, through `--env-file` or a discovered `.env`, and all three must
use the same new migration ID: the plan is bound to both.

```shell
powercontext server processing-migrate --action plan --env-file powercontext.env \
  --migration-id remove-generation-1 --backup auto
powercontext server processing-migrate --action apply --env-file powercontext.env \
  --migration-id remove-generation-1 --plan-id <plan_id> --backup auto --maintenance-confirmed --yes
powercontext server processing-migrate --action verify --env-file powercontext.env \
  --migration-id remove-generation-1
```

`plan` prints the `plan_id` that `apply` accepts. Without `--plan-id`, `--backup` and `--yes`, a non-interactive `apply`
stops with `confirmation_required`; a migration ID other than the one `plan` used stops with `plan_changed`. After an offline
switch, wait for `verify` to report `"server_ready": true` before starting the Server with the new configuration.
For interactive confirmation, other backup choices and
resuming an interrupted `apply`, see [Artifact processing migration](../operate/artifact-processing-migration.md).

A database that stores vectors takes the same switch. Keep the Embedding settings that created its vectors in the
configuration that every step loads, together with the new Generation settings. A missing or different Embedding
Profile stops the switch with `embedding_profile_mismatch`. Vectors stored before the switch stay searchable.

## Use an existing subscription

The Server can generate Memory, Experience, and Profile with a subscription you already have instead of a Generation
API key: Codex CLI, Claude Code, GitHub Copilot, Grok CLI, Gemini CLI, Qwen Code, or Kimi Code. Make the subscription's
sign-in available on the Server host, then set the generation model to that subscription's provider prefix. For Codex CLI:

```dotenv
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-codex:<model-name>
```

Leave `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL` and `POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS` unset.
The wizard does not offer subscriptions yet, so edit these values in the saved `.env`.

Check the scope before you switch:

- Topic Memory and Dream are not supported. Remove explicit Topic Memory processing or scheduling first.
- Keep built-in [inference protection](../operate/inference-protection.md) in its default `disabled` mode.
- Embedding still needs its own connection.
- Generation counts against the subscription's usage limits, and the account must have access to the selected model.

[Reuse existing subscription credentials](../../development/pydantic-ai-inference.md#reuse-existing-subscription-credentials)
lists the model prefix, sign-in, and credential renewal for each subscription.

## Full capabilities do not generate every Artifact from every message

| Capability | Conditions for generation |
| --- | --- |
| Memory | Captured Sources, working Generation, and enabled Memory processing |
| Topic Memory | Meaningful Source evidence, Generation settings supported by Topic processing, and enabled Topic scheduling |
| Profile | Working Generation, Profile scheduling, and an enabled generation policy for the target Scope |
| Experience | A `task-outcome` Source with task-result semantics; produces a Candidate pending review by default |
| Skill | On-demand generation, without a fixed “every chat creates a Skill” schedule |
| Semantic retrieval | Working Embedding and compatibility with the existing vector Profile and dimension |

Memory, Topic Memory, and Experience have separate inspection intervals. Profile uses a separate cron schedule.
The wizard writes the selected recommendations into your configuration; not every Artifact completes once every 60 seconds.
A Generation request timeout, total Worker timeout, and inspection interval control different limits.

Ordinary conversation is not sufficient evidence for every Experience or Skill workflow. Supply task outcomes and
complete review through the [experience workflow](../workflows/create-and-review-experience.md).
Profile review is described in [Scope profiles](../workflows/use-profiles.md).

## Check after startup

In the Server terminal:

```bash
powercontext config validate --env-file .env
powercontext server run --env-file .env
```

In another terminal, load only the client file:

```bash
set -a
. ./.env
set +a
powercontext ready
powercontext capabilities
```

Check both database/Runtime readiness and configured model dependencies. `degraded` does not prove model extraction works.
If search offers only `auto, fts` rather than `vector, hybrid`, check the Embedding connection, Profile, and dimension.
Do not load the Server's model credentials into the Agent terminal; the client file contains its connection settings.

## Enable a Profile policy for the Scope

Create and bind a real Scope following [Quick Start](quickstart.md#3-create-a-scope-and-install-the-codex-plugin),
then reload the client environment. The following example enables review-required generation for the Codex Scope.
For Claude Code, use `POWERCONTEXT_CLAUDE_SCOPE_ID` in the first line.
Read the current policy version, using version 0 only when the policy does not exist (404):

```bash
export POWERCONTEXT_TEST_SCOPE_ID="$POWERCONTEXT_CODEX_SCOPE_ID"
python3 - <<'PY'
import json
import os
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

base = os.environ["POWERCONTEXT_CLIENT_SERVER_URL"].rstrip("/")
scope = quote(os.environ["POWERCONTEXT_TEST_SCOPE_ID"], safe="")
url = f"{base}/v1/scopes/{scope}/profile-policy"
headers = {
    "Authorization": "Bearer " + os.environ["POWERCONTEXT_CLIENT_API_TOKEN"],
    "Content-Type": "application/json",
}
try:
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        version = json.load(response)["version"]
except HTTPError as error:
    if error.code != 404:
        raise
    version = 0
payload = json.dumps({
    "generation_enabled": True,
    "activation_mode": "review_required",
    "expected_version": version,
}).encode()
with urlopen(Request(url, data=payload, headers=headers, method="PUT"), timeout=30) as response:
    print(json.dumps(json.load(response), indent=2))
PY
```

If another operation changes the policy concurrently, read the latest version before retrying a conflicting update.
Do not use a fixed `expected_version: 0` for every update. The configured cron processes eligible Scopes with new Sources.
Review mode creates a Candidate without replacing the active Profile until approval. Enabling the policy does not
immediately generate content. To test existing input immediately, see Profile flush in [Scope profiles](../workflows/use-profiles.md).

## Verify extraction and recall

Follow the primary [Quick Start check](quickstart.md#4-verify-memory-in-your-selected-mode):

1. Agent input arrives as Source evidence in the bound Scope.
2. Topic Memory contains a related topic and evidence.
3. After a second related Source, topic content or revision history reflects the update.
4. A new session recalls the content from the same Scope with citations.

To diagnose Memory extraction separately, flush the same Scope after real Source evidence has arrived:

```bash
curl -fsS -X POST "$POWERCONTEXT_CLIENT_SERVER_URL/v1/memory/flush" \
  -H "Authorization: Bearer $POWERCONTEXT_CLIENT_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"scope_id\":\"$POWERCONTEXT_CODEX_SCOPE_ID\"}"
```

Check the returned cursor and the Scope's Memory/Source references. `idle` can mean background processing already ran;
it does not necessarily mean no memory exists. Memory flush does not complete all Topic/Profile/Experience processing.
Use `powercontext stats --scope-id "$POWERCONTEXT_CODEX_SCOPE_ID"` to inspect usage.

Inspect `previous_cursor` and `current_cursor` from `flush`, then list current memories. Each list item contains its real
`artifact` reference, content, state, and `state_version`; continue with `next_cursor`. To inspect Source evidence, read
the exact Artifact revision and its lineage.

```bash
curl -fsS -X POST "$POWERCONTEXT_CLIENT_SERVER_URL/v1/atomic-memory/list" \
  -H "Authorization: Bearer $POWERCONTEXT_CLIENT_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"scope_id\":\"$POWERCONTEXT_CODEX_SCOPE_ID\",\"limit\":50}"
```

| Symptom | Check first |
| --- | --- |
| No Source | Hook loading, capture setting, matching URL/token/Scope |
| Source exists but topic stays unchanged | Topic schedule, model errors, Worker status, and whether evidence warrants an update |
| Timeouts | Connectivity, model latency, request/Worker timeouts; changing only the inspection interval is insufficient |
| Dashboard and Agent show different data | Server URL and real Scope ID |
| New session cannot find content | Scope binding, context assembly/explicit search, saved records, and citations |

See [Troubleshoot](../operate/troubleshoot.md) and the [configuration reference](../operate/configuration.md).
