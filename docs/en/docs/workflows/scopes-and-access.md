---
title: Scopes and access
description: Separate project context, bind Agents to Scopes, and authorize access.
---

# Scopes and access

A Scope selects a project context boundary. Its opaque ID identifies data; it does not authenticate the caller or
grant permission to access that data.

## Separate projects and bind an Agent

1. Read the default Scope with `GET /v1/scopes/default`, or create an independent Scope with `POST /v1/scopes`.
   Keep the returned `scope_id`; do not derive it from a directory, repository name, or Agent session ID.
2. Select that Scope through the host's explicit Scope setting or supported persistent binding operation.
   [Host guides](../integrations/index.md) document each setting. Without a binding or explicit selection, hosts can
   share the Server default; changing project directories alone does not establish isolation.
3. Inspect the resolved Scope in host diagnostics or API responses before saving project information.

Parent relationships organize Scopes; explicit context references describe reuse. Neither relationship grants access.
Exact, subtree, and all-Scope views change the selection being inspected, not the caller's permissions.

Binding resolution returns `404 scope_not_found` when no binding is available or an explicitly supplied Scope ID
does not exist. If a durable binding or default pointer exists but its target Scope is missing, the Server returns
`409 scope_binding_target_missing` with the original target ID in `error.details.scope_id`.
Resolution stops at that binding without falling back to later bindings or the default Scope. Client `Ensure()`
implementations must propagate this conflict so an operator can investigate the data loss, restore the original
Scope, or explicitly repair the binding. They must not automatically create a replacement Scope and overwrite
the binding. Direct lookups of missing Scopes still return 404 because an ID alone cannot establish whether the
Scope previously existed.
With enforced access, subject-source writes require contribution access to the bound target before returning this conflict;
callers without that permission receive 403 without the target ID.

## Enable access control

For shared or remote use, follow [deployment authentication](../operate/deploy-server.md#enable-authentication) and
set `POWERCONTEXT_SERVER_ACCESS_MODE=enforced`. The deployment token identifies a single administrator. Use [organization accounts](#onboard-an-organization) for local members or supply an Authentication Provider for external identities. See [Configuration](../operate/configuration.md).

Inspect `GET /v1/access/me` for the active identity and provider capabilities. Roles and Bindings govern Server,
Scope, and Artifact actions. Scope creation requires `server.admin`; Prompt changes require current `scope.admin`.
The ability to read review candidates does not grant permission to approve them.

To let an Agent submit new Experience or Skill Candidates while a separate reviewer decides, assign
`scope.contributor` to the Agent and `scope.reviewer` to the reviewer using distinct authenticated identities.
Keep reviewer credentials out of the Agent's environment. A Principal holding both permissions can approve its own
Candidate. Follow [Separate Agent submission from review](review-candidates.md#separate-agent-submission-from-review)
for role-assignment examples, rejection and resubmission, and existing-Artifact permission limits.

Scheduled processing needs an authorized background Principal. Tag queries require `scope.read`, while editing a
target's tags follows that target's write permission. Use [Tags](manage-artifact-tags.md) and
[Scope profiles](use-profiles.md) for the corresponding workflows.

## Team access

Give each member their own identity. Use the Dashboard for interactive sessions and separate personal access tokens (PATs) for tools.

## Onboard an organization

Start the Server with enforced Access, a deployment administrator token, and persistent storage shared by Scope and Access.

```dotenv
POWERCONTEXT_SERVER_ACCESS_MODE=enforced
POWERCONTEXT_SERVER_AUTH_TOKEN=<deployment-administrator-token>
```

Use the deployment administrator token to call `POST /v1/org-bootstrap` with the organization `name`, `slug`,
and the first administrator's `email`. The code has no organization association. Share the returned
`invitation_code` with that person. Redeeming it creates the organization and activates its first administrator.
Organization administrators issue subsequent codes for that organization through
`POST /v1/orgs/{slug}/members/invite`. Existing accounts accept pending invitations through
`POST /v1/my/org-membership-requests/{slug}/accept`.

Members open `/dashboard/join` and enter their invitation code, or follow the private join link. Confirm the invited email and set a password of 15–256 Unicode characters. Spaces are significant. The Python equivalent is `await client.register_organization_account(code, password=password, name=name)`. Registration returns the personal Scope ID and sets an HttpOnly session cookie. Invitations are single-use. If the response is lost, sign in with the same email and password. Reusing the invitation returns `409`.

In **Account security**, create a separate named PAT for each tool. Select `read` for retrieval, `contribute` for reading and writing, `review` for review decisions, or `workspace` for supported workspace operations. Limit the token to selected Scopes or explicitly allow all authorized resources. A PAT can only narrow current grants and cannot manage accounts, memberships or permissions. Organization removal revokes all local PATs.

Copy the secret once into the host's credential store. Use `PowerContextClient(base_url, token=pat)` or send `Authorization: Bearer <pat>` to the API or MCP. A repeated creation request with the same idempotency key returns metadata only. Revoke the token and issue a replacement if the secret was lost. For members without `server.observe`, use an explicit Scope ID or discover readable Scopes through `POST /v1/access/resources/list` with `{"action":"scope.read","resource_type":"scope"}`.

Server replicas use the same Access deployment ID and cursor signing secret. Embedded deployments can pass
an existing account directory to `create_server_app` for authenticated accounts provisioned outside PowerContext.

Each member, team, and project gets a dedicated root Scope. Use the Scope API to organize independent
Scopes into trees. Creating or moving an independent Scope under a managed root returns `422`.

Active organization administrators can list, grant, replace, and revoke Scope roles on every team and project
through `/v1/access/bindings`. This includes restoring access after the last direct administrator leaves.
Organization administrators cannot demote or remove themselves. Their organization role alone grants no
memory access, content editing, review, or Artifact sharing privileges.

The owner of a new personal Scope receives `scope.admin`, `scope.contributor`, and `scope.reviewer`.
These grants follow membership and cannot be transferred or removed through the Access API.

Workspace and Session keys are shared across callers. Resolution stops at the first match, even if access is denied.
The caller needs `scope.read` on the selected Scope. For independent Scopes, `server.observe` still permits
descriptor inspection. Creating or clearing a binding requires `scope.admin` or organization administration
for a team or project. Rebinding requires management of both targets. Deployment administrators retain control
of independent bindings and can clear stale keys without reading personal content. The deployment default
still requires `server.admin` to change. Binding management does not grant permission to write content.
Key kinds other than `workspace` and `session` still require `server.observe` to resolve and `server.admin` to modify.

A project creator receives `scope.admin` and `scope.contributor`. A new team starts without members.
Assign people to the team before granting them roles. Any active organization member can administer a
project with an explicit `scope.admin` grant. Team administration through that grant requires current team
membership. The grant applies only to the specified Scope and does not include `scope.read`.

Demotion removes organization-wide authority and preserves valid direct grants. Leaving a team revokes
that team's bindings while preserving project access. Removal from the organization revokes the member's
bindings across its managed Scopes. Rejoining does not restore revoked grants.

On a managed Scope, the original Artifact owner needs a current `scope.contributor` grant to exercise owner
permissions. Returning to a team or receiving only `scope.admin` does not restore content access. A viewer
grant or an explicit Artifact share still permits its own reads. Restoring `scope.contributor` lets the owner
edit the original Artifact again. Independent Scopes retain their existing ownership rules.

To run automatic Source processing on a managed Scope, grant `scope.contributor` on that Scope to the service identity
configured by `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID`. The worker checks the current Access grant and
Scope ownership when it runs. Direct HTTP requests from the same service identity still follow the usual organization
eligibility checks.

Active organization administrators can use `GET /v1/orgs/{slug}/members` to find each member's current
`personal_scope_id`. Inactive memberships return `null` for this field. Removed members leave the roster
and receive a new personal Scope if they rejoin. Members can use `GET /v1/my/org-session` to find their own
personal Scope ID.

Rotating or disabling a background service leaves existing grants in place. Personal Scope owners and organization
administrators can use `POST /v1/access/bindings/list` to find former grants. Specify the personal Scope in
`management_resource` and set `state` to `active`. The former service ID is optional. Owners can see all their
bindings. Organization administrators inspecting another member's personal Scope can list only Scope roles granted
to services. They cannot view member grants, Artifact shares, or personal content.

To revoke the former service's `scope.contributor` grant, send the binding's `binding_id`, its `version` as
`expected_version`, and a new `idempotency_key` to `POST /v1/access/bindings/revoke`. Restoring the former
configuration does not restore a revoked grant. Only the currently configured background service is eligible for
new or replacement service grants.

Explicit Dream requests use the original requester's current permissions on both managed and standalone Scopes.
Revoking the requester's required access before commit prevents publication. Revoking only the service grant
blocks automatic processing and leaves the requester's Dream authorization intact.

For the membership, team, and project interfaces, see [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857).

## Share experiences with a team or project

Suppose you work on both Orders and Search. Share the Orders troubleshooting Scope with Orders alone. Put the load testing Scope in a separate share and grant it to both projects. All recipients of a share can receive eligible new Experience revisions written by anyone in its selected Scopes. Joining a project or creating a Scope never expands a share.

### Manage shares in the Dashboard

Sign in to the Dashboard with an account and open **Memory sharing** (`/dashboard/sharing`).

- **Members** create a share in **My shares**, search for source Scopes by name and save the selection. Add readable teams or projects one at a time. Check the sources and recipient before consenting to retained copies and skill derivation with Dream. Adding sources to an existing share lists every affected recipient. Create a separate share to add a source for just one project.
- **Direct administrators of the receiving Scope** select a team or project in **Subscriptions**. Subscribe to an invitation or enable automatic subscription for that member. The rule covers only shares that the member explicitly grants to this Scope. Before the first invitation, choose **Add rule by member ID** and use the ID the provider copied from **My shares**. Manual opt-outs stay in effect.
- **Check delivery** separately from subscription status. A pending invitation still needs acceptance. A subscription authorizes pulls of future revisions and does not guarantee a copy exists yet. Earlier revisions are skipped. With read access, open **View experiences** to check copies or **Choose experiences for Dream** to start a separate workflow. If permissions or versions change, reload and verify the selection before resubmitting.

### Manage shares through the API

All paths below use the `/v1/orgs/{slug}` prefix. Use an account session. Organization origin and CSRF checks apply to writes.

1. As the provider, send a name, a unique `request_id` and `entries` to `POST /shares`. Each entry specifies a `source_scope_id` and `family: experience`. Choose your personal Scope or a standalone Scope where you have both `scope.admin` and `scope.read`.
2. Read the share version from `GET /shares`. Send `expected_version`, a `recipient` (team or project `kind` and `id`) and `families: [experience]` to `POST /shares/{share_id}/grants`. You must have read access to the destination and explicitly confirm `retain: true` and `derive_skill: true`. To expand the share, submit the full entry list to `PUT /shares/{share_id}/entries` and confirm all affected grants in `confirmed_grant_ids`.
3. As a direct Scope administrator at the destination, inspect invitations with `GET /share-inbox/{kind}/{recipient_id}`. Send the expected grant version, family list and `enabled: true` to `PUT /share-grants/{grant_id}/subscription`. Alternatively, use `PUT /auto-subscriptions` to enable automatic subscription for a recipient, provider member ID and family. Use `expected_version` 0 for the first rule. A manual opt-out overrides the rule.
4. Grant the service specified by `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID` the `scope.contributor` role at the destination. Server pulls revisions written after subscription or source activation. The service needs no source read grant. Look up the receipt for a destination copy with `GET /deliveries/{scope_id}/{artifact_id}/{revision}`. Only readers of the original can see its identifiers.

A pull takes only the latest active revision of each changed experience. Inactive originals do not fall back to earlier revisions. Later updates keep the same copy ID and each delivered revision retains its receipt. Synchronized content is read-only.

`GET /shares` returns `inactive_source_scope_ids`. The inbox shows only aggregate source availability as `available`, `partial` or `paused`. After restoring interrupted read or administration access, send the full selection, current version, all non-revoked grant IDs and the affected `renew_source_scope_ids` to `PUT /shares/{share_id}/entries`. Renewed sources start at that point. Other sources keep their progress. An empty selection pauses all sources. A manual opt-out survives revocation and regrant of the same share.

Unsubscribing or revoking a grant with `POST /share-grants/{grant_id}/revoke` stops future pulls. The recipient retains delivered copies. Delivery never starts Dream. Members can select copies alongside local experiences for `derive_skill` in the destination Scope. Approval publishes the resulting Skill.

## Recover external ownership writes

When `create_server_app` composes the built-in Runtime with relationship/audit stores outside its business transaction,
supported creation hooks persist ownership intents in `pc_access_owner_recovery`. A failed delivery returns 503 even
when the domain object has committed. Keep the original database: the Server retries pending intents after restart.
Do not repeat a non-idempotent create blindly, assign the retrying user as owner, or edit an intent's payload.

An operator with access to the embedded application can inspect metadata and explicitly retry an accepted intent:

```python
recovery = app.state.owner_recovery
if recovery is not None:
    pending = await recovery.pending(scope_id=scope_id, limit=100)
    for operation in pending:
        if operation.reason == "payload_invalid":
            # Investigate the damaged intent by its operation_id; replay rejects it.
            continue
        await recovery.replay(operation.operation_id)

    after = None
    while True:
        page = await recovery.inventory_gaps(scope_id, kind="artifact", after=after, limit=100)
        # Export page.items only to the trusted operator's destination.
        after = page.after
        if after is None:
            break
```

`pending` also accepts an `after` operation ID for pagination. An intent whose stored payload cannot be decoded or
does not match its stored row identity is listed with `reason="payload_invalid"`, its `operation_id` and `scope_id`,
and no payload fields; replaying it fails with `owner_recovery_payload_invalid`. Use `kind="candidate"` to inventory
proposed-owner
attestations. Inventory returns identity metadata, never Artifact or Candidate bodies. Its `after` cursor follows
scanned identities, so an empty `items` page may still have a continuation. `unknown` means no trusted intent exists;
`delivered_relation_missing` means a completed receipt no longer has its relation; `legacy_selector_required` means a
Memory collection needs an explicit entry inventory. These require an operator policy based on trusted original
evidence; replay does not accept a new owner or restore completed receipts whose external relation was deleted.
An existing independent read grant remains valid and does not fill the ownership gap.

External Artifact recovery requires event-idempotent `append_audit_once`; missing capability fails before the domain
commit. Relationship writers must enforce their existing immutable owner/key and exact Candidate target contracts.
Conflicts remain pending for investigation. Completed receipts are retained. Keep them with the business database's
backup and retention policy. No public recovery HTTP/MCP endpoint or CLI is provided.

The recovery tests use two separate real SQLite databases with injected delivery/acknowledgement failures, process
lifecycle restart, and concurrent replay. They do not establish acceptance for a remote relationship service,
OceanBase/MySQL, multiple Server nodes, or custom Runtime assemblies without commit hooks.
