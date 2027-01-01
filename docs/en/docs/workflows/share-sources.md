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

Use `POST /v1/source-subscriptions` for both steps. Pass all parameters in the JSON body. The endpoint rejects
query parameters. Set `source_scope_id` to the Scope that holds the original
and list 1 to 100 distinct receiving Scopes in `targets`. **Include `source_id` to deliver just that message.
Omit it to subscribe to future messages.** A blank or null ID is invalid.

Each target commits independently. Even on HTTP 200, check every item in `results` in request order.
Each item identifies the receiving `scope_id`. A failure returns `status=failed` and a `reason` such as
`access_denied`. Duplicate targets or invalid inputs reject the entire request with HTTP 422 before any writes.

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

`processing_enabled` defaults to `true`. Scope responses omit this default and return `false` when paused. The team Scope stores and distributes messages while processing is off.
Source-driven generation and flush cannot advance its processing cursor. Existing Artifacts remain readable
and manual writes still work. To change the setting, send the current Scope fields and `expected_version`
to `PUT /v1/scopes/{scope_id}`. Omitting the flag preserves it. Re-enabling resumes from the saved cursor,
subject to the configured models and family policies.

The worker checks each Dream before starting an attempt, including Skill, Handoff, and Prompt Dreams. When processing is paused, a Dream that selects Sources directly stays queued without spending an attempt. A Dream that selects only existing Artifacts can still run. Each queue runs in submission order, so a paused Dream at the front also delays later Dreams in that queue. Reviewers can approve an existing Candidate if its inputs remain available. A Profile decision that advances the Source cursor must wait for processing to resume.

## Deliver one message

With `source_id`, the Server delivers the message synchronously. It writes no subscription record and leaves
any existing revision and distribution watermark unchanged. Each target may specify `subject_id` and `purpose`.
Omit `rule` and `expected_revision` for this request.

Use a captured, nonblank plain-text Content Source eligible for generation. Structured objects or arrays,
Working Notes, handoff receipts, Task Outcomes and references cannot be shared. All readers of the receiving Scope
can see the text and metadata through the reference. The Server fills in `metadata.scope_reference` on references.
An original field with that name is visible only when reading the original. Check that both text and metadata are suitable for this audience.

```python
api("POST", "/sources/content", {
    "scope_id": group, "source_id": "M1", "content": "Lin will publish the schedule on Friday.",
})
original = f"/scopes/{group}/sources/content/M1"
result = api("POST", "/source-subscriptions", {
    "source_scope_id": group, "source_id": "M1",
    "targets": [{"scope_id": personal, "subject_id": "lin", "purpose": "Follow up on tasks"}],
})["results"][0]
if result["status"] == "failed":
    raise RuntimeError(result["reason"])
ref = result["source_ref"]
inbox = f"/scopes/{personal}/sources"
record = api("GET", f"{inbox}/{ref['source_type']}/{ref['source_id']}")
print(record["content"], record["origin_scope_id"], record["origin_ref"])
```

A first delivery returns `delivered` with a `source_ref` and `journal_position`. Retrying the same delivery
returns `existing` with the same reference and position. The first delivery fixes the original and the
receiving perspective. A conflicting purpose or subject returns `failed` with a reason.

An original has `storage_kind=inline`. A readable reference has `storage_kind=scope_reference`,
`reference_state=active`, `origin_scope_id` and `origin_ref`. Use the Source ID from `source_ref` to look
up the reference in the personal Scope. List responses omit unavailable items.

## Subscribe to new messages

Omit `source_id`. A first subscription needs only the two Scope IDs. The Server defaults to `rule=all`
and `expected_revision=0`. It returns `subscribed` and the public revision in `subscription`. The worker
delivers eligible messages asynchronously, starting after the current team journal head. The publisher must
set `metadata.publish_to_subscribers` to the JSON boolean `true`. Deliver older messages individually as above.

```python
pair = f"/scopes/{personal}/source-subscriptions/{group}"
result = api("POST", "/source-subscriptions", {
    "source_scope_id": group,
    "targets": [{"scope_id": personal}],
})["results"][0]
if result["status"] != "subscribed":
    raise RuntimeError(result["reason"])
subscription = result["subscription"]
api("POST", "/sources/content", {
    "scope_id": group, "source_id": "M2", "content": "Lin moved the deadline to Monday.",
    "metadata": {"publish_to_subscribers": True},
})
deadline = time.monotonic() + 15
while True:
    current = api("GET", pair + "?limit=1")["items"][0]
    if current.get("blocked_reason"):
        raise RuntimeError(current)
    if current["distribution_watermark"] > subscription["start_after"]:
        break
    if time.monotonic() > deadline:
        raise TimeoutError(current)
    time.sleep(0.5)
print(current, api("GET", inbox)["items"])
```

The watermark counts journal positions checked, including skipped messages. Model processing advances
independently. For missing deliveries, check `blocked_position`, `blocked_reason`, `conflict_count` and
`last_conflict_reason`. Page through older revisions with `?before_revision=<next_before_revision>`.

To receive only messages involving Lin, add `"rule": "related", "subject_id": "lin"` to the target.
The publisher must include `"lin"` in `metadata.related_subject_ids`, an array of nonblank strings.
These fields grant no permissions. A missing subject for `related`, or an explicit `null` for `rule` or
`expected_revision`, rejects the entire request with HTTP 422.

Retrying the same request while its revision is current returns `subscribed` with the original starting
position. To change or restart a subscription, send the complete target settings, including `rule` and
the current revision as `expected_revision`. Stopping also requires the current revision. If a target returns
`failed` with `revision_conflict` or a stop returns HTTP 409, read the latest revision before deciding whether
to retry. A delayed first request cannot restart a stopped subscription.

## Plan for large groups and short replies

Reuse one Scope per group and one per consumer. Subscribing, stopping and delivering messages create no
Scopes. If 64 people subscribe with `all`, one published message can add 64 references and 64 evidence
bindings. Each consumer with processing enabled can incur its own model costs. For short messages, the
references, evidence bindings and indexes can take more space than separate copies. Each subscription change also
retains a revision.

The worker checks up to 128 journal positions per subscription revision in a batch. With `related`, it still
checks the interval for every subscriber, but only matching subscribers receive references. A group used
only for storage and delivery can keep `processing_enabled` off.

Stopping a subscription fixes its last eligible journal position. The worker keeps checking that revision
until it reaches the cutoff, unless its delivery grant is revoked or expires. Completed revisions remain in subscription
history and leave the polling index's active range. Each recipient commits independently. If one transaction
rolls back, that recipient keeps its last committed watermark and other recipients can continue.

For a reply such as “Yes”, set `metadata.context_ref` to the earlier message in the same original Scope,
for example `{"source_type":"content","source_id":"M1"}`. If the recipient needs M1, deliver it separately
before the reply. Generation can add at most one explicitly linked message per input, using only readable, eligible
material already in the receiving journal through the window's upper bound. It uses spare slots and the same
text and model budgets as the rest of the window. It never follows another hop or replays a completed
window when M1 arrives late.

Atomic Memory, Topic Memory and Profile each consume the receiving journal, prioritizing current messages
and explicit links. When space permits, Atomic Memory labels the evidence IDs of current shared messages
and linked predecessors, even without role information. When several people reply to the same message,
the model should record each speaker's action separately.

To interpret short replies such as “Done”, each family can read consumed material from the 10 receiving
positions before the first input in the current window. For each origin and subject, select up to four earlier messages in original order.
Skip messages already cited, unavailable messages and bodies over 2,048 characters. This read-only
background takes no new-message slots, cannot be cited independently and never advances the cursor.
Use `context_ref` for messages far apart.

The delivery's `subject_id` identifies the person of interest. Optional `sender_id`, `mention_ids`
and `reply_to_sender_id` help distinguish the speaker, people mentioned and reply recipient.
Read-only background and role hints share the family's input budget, add at most 2,048 estimated
input tokens and shrink or drop out when space is tight.

Lin has an indexing task in both the inventory and orders project groups. Only the inventory group
reports that the index is ready.

- Atomic Memory records facts from a single origin and automatically updates only memories from that
  same origin. The orders task stays open. The recipient's private material counts as one origin.
- Topic Memory can combine origins. An update must cite at least one item from an origin supporting the
  existing topic. Inventory feedback alone cannot revise an orders-only topic. Within an origin the
  model still needs to identify the specific matter. A late message can supply the index key as earlier context
  in the detail while the current title and summary still show that the task is complete.
- Profile can combine current facts and enduring traits clearly attributed to the same person across
  sources. For example, “Your adapter is at reception” can establish ownership. Omit the temporary
  location. A single assignment does not establish a profession, skill or preference.

Suppose a group discusses a Friday deadline, proposes Wednesday development and Thursday testing, then says “Agreed, @Lin.” If only the last message matches `related`, Lin receives only that message. When all three messages are suitable for Lin, capture the decision as one Source and tag Lin on it. For separate messages, deliver the proposal first and link the reply to it with `context_ref`. The worker never browses the group for extra context.

### Process one origin per batch

Once a Scope receives shared references, Atomic Memory, Topic Memory, Profile and Experience each track progress by origin. Each original Scope counts as one origin. Direct writes form one group. A batch consumes new material from one origin. Private-only Scopes keep contiguous windows. Each family advances independently of other families and subscription delivery. More origins can increase batch counts and model calls.

Suppose a personal Scope receives four alternating messages from the inventory and orders groups.
The first Atomic Memory window can consume positions 1 and 3, leaving the contiguous cursor at 1. The next consumes
2 and 4, moving it to 4. If generation produces invalid output for inventory, orders can proceed while
inventory waits to retry. In that case `status` can be `processed` while `current_cursor` stays at 0.
Use `processed_source_count` for the number of primary inputs and `remaining_work` to detect a backlog.

One scheduled scan can start work on both groups for Atomic Memory, Profile and Experience. Each invocation takes one batch and commits the request for the next registered batch with the cursor. A restart preserves the request. Worker capacity, model latency and review can still delay processing. A new page can wait until the next scan.

Later messages from the same origin wait behind the failed batch. Automatic retries have no attempt limit. The delay starts around 30 seconds and doubles up to 30 minutes. When all batches are waiting and no new page can be scanned, a manual Atomic Memory or Profile flush or Experience incubation can retry the earliest one immediately. Use this after repairing the model. Polling the flush endpoint can repeat billable requests.

**Diagnosis.** On a process that observes the scheduler, `GET /v1/scopes/{scope_id}/processing-status` and `POST /v1/stats` with `include_processing` show `retry_wait` when only delayed work remains. The earliest pending retry supplies `retry_failures`, `next_check_seconds` and `last_error_code`. An invocation failure takes precedence. Success on another origin does not clear the error. The response omits origin identifiers and model text. An API-only process without a Supervisor reports durable progress, with no executor observation.

- Topic Memory can process several batches per run. It catches up when every position is complete. Use the Topic Memory recovery workflow for exhausted budgets.
- All origins update one Profile. Even an unchanged result can consume inputs. Pending review pauses later batches. Approval or explicit rejection consumes only the reviewed batch. In free-form Profiles covering multiple facts, paraphrases may lose their link to a specific original. A late message can still overwrite a newer fact. Use `review_required` when messages can arrive out of order.
- Built-in Experience extracts candidates only from the receiving Scope’s own `task-outcome` records. Ordinary chat advances the cursor without calling the Experience model. Task Outcomes remain ineligible for sharing.

A cursor tracks up to 64 unfinished origins and 256 explicit positions, subject to a serialized size
limit. At capacity, new messages wait in the receiving journal. Upgrade all readers, writers and backup
tools before processing shared references. To use mixed windows, set
`RuntimeConfig(source_independent_cursors=False)`. The updated runtime finishes registered work
before combining new messages. Older versions cannot read a cursor with outstanding gaps.

## Stop delivery or clear a message

When Lin leaves the team, the application can call `stop`. The worker finishes the interval through
`stop_after` while the delivery grant remains valid. Lin’s personal Scope retains M1 and M2 for reading and
processing. A new subscription starts at the then-current journal head.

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

**Sharing permissions govern delivery.** One-time sharing checks permissions at delivery. Ongoing
subscriptions store the delivery grant only on the subscription revision. The worker rechecks it for each
batch. If the worker confirms that an original binding is missing, revoked or expired, the revision stops
delivering, including messages still pending before the cutoff. Explicitly resubscribe after permission is restored. Revoking a shared binding affects
all subscription revisions that depend on it.

If an application publishes for the group, revoking Lin’s viewer role on the group does not stop the application’s deliveries. To stop pending deliveries to Lin, revoke the publisher’s contribution binding on Lin’s Scope. Revoking the publisher’s group binding can affect every subscriber using it. Previously delivered references still follow the receiving Scope’s read permissions.

**After delivery, the receiving Scope’s existing permissions apply.** Reading subscriptions and references
requires only `scope.read` on the receiving Scope. Losing that permission makes reads return 403. References
store no delivery grants. Revoking a delivery grant leaves delivered references available for reading,
processing, commit, and review. Purging the original still invalidates its references. Deployments with
access control disabled have no per-member revocation.

Before upgrading the Server, update clients that reject unknown response fields, including older strict
Python SDKs. Scope and Source reads now include additional fields. Follow the
[database migration guide](../operate/database-migrations.md) for existing deployments.
