---
title: Share Sources across Scopes
description: Share one text Source, subscribe to future messages, and manage access to delivered references.
---

# Share Sources across Scopes

A team records a decision once. Lin's personal Scope receives a reference with its own Source ID and journal
position. Readers see the original text and metadata. Each Scope can process its own journal independently.

Run the Python snippets in order against a disposable [local Server](../develop/api-quickstart.md).
The example creates two Scopes, shares a message, subscribes to updates, then clears the first message.
No model is required. If the Server uses Bearer authentication, set `POWERCONTEXT_TOKEN` for that Server.

## Choose which Scope processes the messages

```python
import json
import os
import time
from urllib.request import Request, urlopen
from uuid import uuid4

base = os.environ.get("POWERCONTEXT_URL", "http://127.0.0.1:8000").rstrip("/")


def api(method, path, data=None):
    headers = {"Content-Type": "application/json"}
    if token := os.environ.get("POWERCONTEXT_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    body = None if data is None else json.dumps(data).encode()
    request = Request(base + "/v1" + path, data=body, headers=headers, method=method)
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def create_scope(title, enabled):
    return api("POST", "/scopes", {
        "title": title, "summary": "Planning", "idempotency_key": str(uuid4()),
        "processing_enabled": enabled,
    })["scope_id"]


group = create_scope("Team", False)
personal = create_scope("Lin", True)
```

`processing_enabled` defaults to `true`. The team Scope stores and distributes messages while processing is off.
Source-driven generation and flush cannot advance its processing cursor. Existing Artifacts remain readable
and manual writes still work. To change the setting, send the current Scope fields and `expected_version`
to `PUT /v1/scopes/{scope_id}`. Omitting the flag preserves it. Re-enabling resumes from the saved cursor,
subject to the configured models and family policies.

When Dream and Source processing share a queue, the worker checks the request at the front before starting an attempt. While Source processing is paused, a Dream that selects only existing Artifacts can run without advancing the Source cursor. A Dream that selects Sources directly stays queued until processing resumes, without spending an attempt.

## Deliver one message

Use a captured, nonblank plain-text Content Source eligible for generation. Structured objects or arrays,
Working Notes, handoff receipts, Task Outcomes and references cannot be shared. Anyone authorized to read
a delivered reference can see the complete text and metadata. Check both before sharing.

```python
api("POST", "/sources/content", {
    "scope_id": group, "source_id": "M1", "content": "Lin will publish the schedule on Friday.",
})
original = f"/scopes/{group}/sources/content/M1"
result = api("POST", original + "/share", {
    "targets": [{"scope_id": personal, "subject_id": "lin", "purpose": "Follow up on tasks"}],
})["results"][0]
if result["status"] == "failed":
    raise RuntimeError(result["reason"])
ref = result["source_ref"]
inbox = f"/scopes/{personal}/sources"
record = api("GET", f"{inbox}/{ref['source_type']}/{ref['source_id']}")
print(record["content"], record["origin_scope_id"], record["origin_ref"])
```

Send 1 to 100 targets per request. Inspect each result even on HTTP 200. A new delivery returns `delivered`.
Retrying the same delivery returns `existing` with the same reference and position. A conflicting purpose or
subject returns `failed` with a reason. The first delivery fixes the original and the receiving perspective.

An original has `storage_kind=inline`. A readable reference has `storage_kind=scope_reference`,
`reference_state=active`, `origin_scope_id` and `origin_ref`. Use the **local** Source ID for the personal Scope's
detail endpoint. List responses omit unavailable items.

## Subscribe to new messages

A subscription starts after the current journal head. Share older messages explicitly.
The publisher must set `metadata.publish_to_subscribers` to the JSON boolean `true`.
Use `related` in large groups to limit fan-out. It requires a `subject_id` matching an entry in
`metadata.related_subject_ids`, an array of nonblank strings. The `all` rule accepts every eligible
message marked for subscribers. These fields grant no permissions.

```python
pair = f"/scopes/{personal}/source-subscriptions/{group}"
subscription = api("PUT", pair, {
    "expected_revision": 0, "rule": "related", "subject_id": "lin", "purpose": "Follow up on tasks",
})
api("POST", "/sources/content", {
    "scope_id": group, "source_id": "M2", "content": "Lin moved the deadline to Monday.",
    "metadata": {"publish_to_subscribers": True, "related_subject_ids": ["lin"]},
})
deadline = time.monotonic() + 15
while True:
    current = api("GET", pair + "?limit=1")["items"][0]
    if current["blocked_reason"] or current["distribution_watermark"] > subscription["start_after"]:
        break
    if time.monotonic() > deadline:
        raise TimeoutError(current)
    time.sleep(0.5)
print(current, api("GET", inbox)["items"])
```

The distribution watermark counts journal positions checked, including messages skipped by the rule.
It does not measure model progress. Inspect `blocked_position`, `blocked_reason`, `conflict_count` and
`last_conflict_reason` when a message is missing. Page through older revisions with
`?before_revision=<next_before_revision>`. Use the current revision as `expected_revision` to change the rule
or stop the subscription. On HTTP 409, read the current revision before deciding whether to retry.

## Plan for large groups and short replies

Reuse one Scope per group and one per consumer. Subscribing, stopping and delivering messages create no
Scopes. If 64 people subscribe with `all`, one published message can add 64 references and 64 evidence
bindings. Each consumer with processing enabled can incur its own model costs. For short messages, the
references, grants and indexes can take more space than separate copies. Each subscription change also
retains a revision.

The worker checks up to 128 journal positions per subscription revision in a batch. With `related`, it still
checks the interval for every subscriber, but only matching subscribers receive references. A group used
only for storage and delivery can keep `processing_enabled` off.

Stopping a subscription fixes its last eligible journal position. The worker keeps checking that revision
until it reaches the cutoff, unless its original grant is revoked. Completed revisions remain in subscription
history and leave the polling index's active range. Each recipient commits independently. If one transaction
rolls back, that recipient keeps its last committed watermark and other recipients can continue.

For a reply such as “Yes”, set `metadata.context_ref` to the earlier message in the same original Scope,
for example `{"source_type":"content","source_id":"M1"}`. If the recipient needs M1, deliver it separately
before the reply. Generation can add at most one earlier message per input, using only readable, eligible
material already in the local journal through the window's upper bound. It uses spare slots and the same
text and model budgets as the rest of the window. It never follows another hop or replays a completed
window when M1 arrives late.

## Stop delivery or clear a message

Stopping lets the worker finish the interval up to `stop_after` while the original grant remains valid.
Delivered references remain readable. A new subscription starts at the then-current head.

```python
print(api("POST", pair + "/stop", {"expected_revision": subscription["revision"]}))
```

Only run the next step to permanently clear the example's M1. It affects the original and **all** its
references. Authorized detail reads then return 410. Purging again succeeds. M2 and previously committed
Artifacts remain in place. Handle removal of those Artifacts separately.

```python
print(api("POST", original + "/purge"))
```

## Manage permissions and upgrades

With [access control](scopes-and-access.md) enforced, sharing and creating or changing a subscription require
`scope.admin` and `scope.read` on the original Scope and `scope.contribute` on the receiving Scope. Use direct
bindings in the built-in relational authorization store in the same database. The background principal also
needs read permission on the original Scope and contribution permission on the receiving Scope. A missing
worker grant blocks delivery until restored. Either Scope administrator can stop the subscription.
Only the original Scope administrator can purge.

Reading subscriptions and references requires `scope.read` on the receiving Scope. References depend on
the exact bindings used for their first delivery. Revoke the relevant binding when a member leaves.
The worker stops delivering under that grant and detail reads return 403. Regranting permission cannot revive
old references. Create a new subscription for future messages. Deployments with access control disabled
have no per-member revocation.

Before upgrading the Server, update clients that reject unknown response fields, including older strict
Python SDKs. Scope and Source reads now include additional fields. Follow the
[database migration guide](../operate/database-migrations.md) for existing deployments.
