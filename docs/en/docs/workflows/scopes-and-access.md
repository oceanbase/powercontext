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
set `POWERCONTEXT_SERVER_ACCESS_MODE=enforced`. The static bearer token represents the deployment administrator.
Organization accounts have individual tokens and principals. Embedded deployments can also configure an Authentication
Provider and an AccessControlService as described in [Configuration](../operate/configuration.md).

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

Members use their own identities through the API, MCP, or host integrations. Deployments with built-in authentication
and the Dashboard enabled (`POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true` with enforced Access) also accept each member's
organization account token for sign-in. Never distribute the deployment administrator token to members. Keep
`POWERCONTEXT_SERVER_DASHBOARD_ENABLED=false` with custom authentication or access control providers.

In the Dashboard, members can browse their team, readable projects, and readable Scopes. Organization administrators
can manage invitations, change team assignments, remove members, and manage project grants. Project creators can immediately
read and write project memories and optionally grant an existing member access during creation. In organization
settings, administrators can delegate project Scope administration separately from memory access. Members with
read access can copy the project Scope ID to use with a connected Agent.

When a link omits the Scope, the home page and built-in content pages open the member's personal Scope. Click the current Scope in the top bar
or press Ctrl+K (⌘K on macOS) to open the Scope switcher.
Choose your personal or team Scope directly, page through projects, or expand independent Scopes.
Search by name or visible path. For results with the same name, locate an independent Scope in the tree to check its
parent before switching. Expanding or locating a Scope keeps the current page open. Choosing a Scope opens the same
feature in that Scope. Runtime state and Cloud-native monitoring display deployment-wide data. Choosing a Scope
from either page opens its overview.

Click the star to pin a Scope. The sidebar shows the three most recent pins. Choose **All pinned scopes** to see the rest.
Pins and recent visits store only Scope IDs in the current browser, separately for each deployment and account. The
Server resolves names and paths using current permissions on each load. Pinning leaves the Server default and permissions
unchanged.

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

In the Dashboard, organization administrators can copy a new account's join link from **Invitations** and send it to
the invited person. Open the link to review the invitation, save the generated access token, and join the organization.
You can also choose **Register with an invitation code** on the sign-in page. To resume after a lost response, use
the same invitation and saved token. Existing accounts sign in with their current credentials and can accept pending
invitations in **My organization**.

The Python client's `register_organization_account` generates a random Bearer token and calls the supplied
`save_token` callback before it sends `POST /v1/org-registration`. The request carries the invitation code
and SHA-256 token digest. Pass the saved token back through the `token` argument when retrying. The client
uses that token for subsequent Bearer requests. The Server stores the account and digest in the shared database.
Use the returned `personal_scope_id` as the explicit Scope for the first session.

Server replicas use the same Access deployment ID and cursor signing secret. Embedded deployments can supply
an Authentication Provider with an account directory for users provisioned outside PowerContext.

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
