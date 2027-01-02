---
title: "RFC 2857: PowerContext Organizations, Teams, and Projects"
description: "Define how organizations, teams, and projects relate, and describe the data model, interfaces, and permissions needed to manage an organization."
---

- Proposal Name: `organization_team_and_project`
- Start Date: 2026-11-26
- RFC PR: [oceanbase/powercontext#2857](https://github.com/oceanbase/powercontext/pull/2857)

# Summary

This RFC defines the PowerContext model for organizations, teams, members, and projects. Organizations directly own teams
and projects. Teams manage members, and a member can participate in multiple projects within the same organization. In
the first version, each shared database serves at most one organization and can be used by multiple Servers.

People using PowerContext independently do not need to create an organization; they continue managing memory through the
existing Server and Scope interfaces, and standalone Scopes in existing deployments keep working as before. In this RFC,
"organization" refers to the management boundary for accounts, membership, and access, which is separate from the Scope
`Organization Parent` defined in [RFC 1345](1345_scope_organization_and_agent_integration.md) for organizing Scopes in a
hierarchy.

# Motivation

Team collaboration requires managing members and team rosters in one place, while team assignment and project
participation represent different working relationships. Moving to another team should leave a member's existing project
permissions intact. An organization also needs to scale by adding Server replicas while keeping rosters, projects, and
authorization decisions consistent.

# Guide-level explanation

## Standalone use and creating your own organization

Standalone Scopes in existing deployments keep working as before, and local solo deployments do not require enabling
organizations.

If Mei wants to start with an organization deployment so she can invite collaborators later, she uses the deployment
administrator credential in an empty deployment to request a signup code with no associated organization. She redeems it
to create her account and default organization, and becomes its first administrator. She starts organizing notes in her
personal Scope and adds teams and projects as needed.

## Join an organization

The organization is where administrators admit users and manage membership. An administrator invites Mei by email
address. If Mei already has an account, she accepts the pending invitation directly. If she does not have an account
yet, the administrator shares an invitation code associated with the organization, and Mei joins when she signs up.
Pending invitations appear in the roster, and Mei can work in the organization once her membership becomes active.

## Create teams and assign project members

An administrator creates the Platform team and two projects, Search and Import. The team roster records that Mei and
Chen belong to Platform. Both projects belong directly to the organization: the administrator grants Mei access to both
projects and grants Chen access only to Search.

```text
Organization
  +-- Platform team ---- roster: Mei, Chen
  +-- Search project --- participants: Mei, Chen
  +-- Import project --- participant: Mei
```

Mei can open Search and Import, and Chen can open Search with the permissions he received. Looking up or recording
decisions in Search is one use case for project memory.

## Move teams, leave a project, and remove a member

Team assignment, project access, and organization membership change independently:

| Administrator action | Mei's team assignment | Mei's project access | Team memory and existing materials |
| --- | --- | --- | --- |
| Move Mei to another team | Switches to the new team | Keeps access to Search and Import | Immediately loses access to Platform team memory |
| Revoke Mei's access to Import | Keeps her current team | Keeps access to Search | Existing Import materials stay in the project |
| Remove Mei from the organization | Clears her team assignment | Ends access to all projects in the organization | Ends team memory access; existing materials stay in their original Scopes |

## Serve one organization from multiple Servers

An operator can add a second Server to serve the same organization. Both Servers share one OceanBase logical database,
so users see the same roster, projects, and authorization decisions from either Server. An administrator can issue an
invitation on one Server, and Mei can accept it on the other.

# Reference-level explanation

## Organization model and Scope ownership

| Level | Scope allocation | Purpose |
| --- | --- | --- |
| Organization | No organization-level Scope in the first version | Manage membership, team rosters, and the project catalog. |
| Team | One dedicated Scope per team | Store memory needed for the team's ongoing work. |
| Project | One dedicated Scope per project | Store project memory for members of the organization participating in the project. |
| Personal | One dedicated Scope per active member | Store personal memory; team or project relationships do not grant read access. |

```text
PowerContext Server
  +-- Organization
      +-- Platform team  ------> Team Scope
      +-- Search project ------> Project Scope
      +-- Mei ----------------> Personal Scope
```

In the first version, each member belongs to at most one team (0 or 1 team); cross-team collaboration is modeled by
participating in multiple projects.

Dedicated Scopes for teams, projects, and active members are newly allocated through the existing Scope creation flow.
The first version does not claim existing standalone Scopes, and a Scope can belong to only one entity. An
organization-managed Scope cannot set `parent_scope_id`. A Scope is published together with its ownership record; a
Scope whose creation is incomplete stays out of all discovery endpoints.

## Registration, invitations, and credential rotation

### Signup and invitation lifecycle

Organization creation and account signup are separate actions that can complete together on first signup in an empty
database. Signup requires a valid invitation code, and **the code's organization association determines whether the
registrant joins an existing organization or creates a default one**:

```text
Register with a valid invitation code -> Create account
  |
  +-- Code has org ID    -> Join that org with the invited role
  +-- Code has no org ID -> Create default org and join as org admin

Both paths -> Activate membership -> Allocate personal Scope -> Consume code -> First session
```

```text
Invite a registered account --> pending membership --> accept / reject
Invite an unregistered email -> pending membership + signup code
                             -> administrator shares code
                             -> signup joins organization
```

Signup and invitation handling follow these rules:

- **Issuance and validation.** A deployment administrator issues an unassociated bootstrap code in an empty database; an
  organization administrator issues a signup code associated with the current organization. A code must be unused,
  unrevoked, and within its 7-day lifetime. A new account inherits the invited email assigned by the administrator. Once
  the database has an organization, issuing or first redeeming an unassociated bootstrap code is rejected.
- **Atomic commit and idempotency.** The account, credential digest, organization record if created, consumed code,
  active membership, personal Scope, and Access binding commit in one transaction. While the organization and the
  original membership remain active and the credential digest has not been rotated, retrying with the same code
  and digest returns the current organization slug and the existing personal Scope ID.
- **Inviting existing accounts.** Existing accounts may only accept or reject pending invitations addressed to them.
  Acceptance activates membership and allocates a personal Scope; rejection marks the record `rejected`. Retries and
  concurrent acceptance must not create duplicate members or personal Scopes. If an account is provisioned externally
  after a code was issued, an administrator can reissue the invitation to bind it to that account for acceptance.
- **Cancellation and removal.** Removing a member deletes the member record. Removing an unregistered invitee also
  revokes signup codes for that organization and email.

### Credentials, session resolution, and rotation

During signup, the client generates and saves a random Bearer token locally and submits its SHA-256 digest with the
invitation code. Subsequent requests use that token through existing Bearer authentication.

An account's default organization is derived from its sole active membership in the deployment, so the first version
needs no extra stored field or organization switch endpoint. In the first organization session, the client selects the
member's personal Scope. When signing in again, the client calls `GET /v1/my/org-session` to resolve the default
organization and personal Scope. The deployment default Scope, existing bindings, and existing data remain intact.
Subsequent Scope selection follows the order in [RFC 1345](1345_scope_organization_and_agent_integration.md) (explicit
selection, persisted binding, configured default Scope). Selecting an organization or Scope does not itself grant read
or write access.

An account can rotate its token by calling `PUT /v1/my/account-token` with its current token and the SHA-256 digest of a
fresh random token:

1. The client saves the candidate token separately first and switches credentials only after confirming the request
   succeeded.
2. In one shared database transaction, the Server verifies the current digest still belongs to the caller and replaces
   it with the new digest; at most one concurrent replacement succeeds.
3. After commit, every Server replica immediately requires the new token. The account ID, membership, and Scope grants
   remain unchanged, and consumed signup receipts can no longer be replayed.
4. If the response is lost, the client can call `GET /v1/access/me` with the new token to verify its account identity.

Static deployment tokens and external identity provider credentials continue to be managed through their own
configuration or provider. Recovering an account after complete credential loss is a separate flow.

## Shared database and multi-replica consistency

Multiple Servers can connect to the same OceanBase logical database and serve the organization together. Replicas share
the deployment identity, accounts, credential digests, organization catalog, members, teams, projects, Scopes, Access
bindings, and invitation verification configuration. Servers connected to different logical databases on the same
physical instance operate independently.

```text
Server A ----+
             +--> OceanBase logical database --> Organization
Server B ----+                                   +-- Teams
                                                 +-- Projects
```

- **Replica independence.** A replica's process identity never enters organization, member, or Scope keys. Requests from
  the same account hit the same membership record and authorization state on any replica.
- **Concurrency and immediate revocation.** Organization creation, invitation consumption, membership mutations, and
  credential rotation rely on shared database transactions and uniqueness constraints; mismatched configuration rejects
  redemption. Replicas must not authorize against stale local state: once member removal, role changes, or permission
  revocations commit, the next request on any replica must observe them immediately.
- **Database migrations.** Migrations are coordinated once per logical database using the existing
  [shared database migration process](../docs/operate/database-migrations.md).
- **Room for future multi-organization support.** Persistence keys, queries, and authorization still carry `org_id`
  explicitly; account identity, the Access deployment identifier, and `org_id` are stored separately, and the route
  `slug` must match the deployment's organization. Existing standalone Scopes keep their current access paths; access to
  an organization-managed Scope must be denied if its ownership cannot be verified.

Shared-database acceptance uses two Servers sharing the same deployment identity and verification configuration:
creating a team and project on Server A exposes the same IDs on Server B; accepting an invitation through either replica
produces one member record and one personal Scope; revoking permissions on A causes the next request on B to be denied;
restarting B still resolves the same organization and Scopes.

## HTTP API

Paths below are relative to `/v1`. Registration uses the invitation code as authorization; all other paths require
Bearer authentication. Outside loopback addresses, bootstrap, registration, and token rotation require HTTPS (unless
insecure remote HTTP is explicitly enabled). The path parameter `slug` is the organization slug, and `member_id` is the
member record ID within that organization.

JSON uses lower snake case field names and RFC 3339 timestamps. Successful object or array responses return `200`
(`201` when creating a team or project; empty arrays indicate no records), and `204` has no response body. A `?` marks
an optional request field.

### Organization, account, and membership endpoints

| Method and path | JSON request body | Success response | Behavior |
| --- | --- | --- | --- |
| `POST /org-bootstrap` | `{email, name, slug}` | `200 OrganizationBootstrapResponse` | Deployment administrator issues an unassociated bootstrap code in an empty database. |
| `POST /org-registration` | `{invitation_code, token_digest, name?}` | `200 OrganizationSession` | Redeems an invitation code to create an account, joining an existing organization or creating a default one. |
| `GET /orgs/{slug}` | — | `Organization` | Active members read organization details. |
| `POST /orgs/{slug}/edit` | `{name?, slug?}` | `204` | Active administrators update the supplied fields. |
| `GET /orgs/{slug}/members` | — | `Member[]` | Active administrators list the full roster and invitation states. |
| `GET /orgs/{slug}/member-kinds` | — | `MemberKind[]` | Active members fetch the fixed role options. |
| `POST /orgs/{slug}/members/invite` | `{email, org_member_kind}` | `200 InviteOrganizationMemberResponse` | Active administrators invite an existing account or unregistered email. |
| `POST /orgs/{slug}/members/{member_id}/edit` | `{member_kind}` | `204` | Active administrators change another member's role; cannot edit self. |
| `DELETE /orgs/{slug}/members/{member_id}` | — | `204` | Active administrators remove another member or cancel an invitation; cannot remove self. |
| `GET /my/orgs` | — | `Member[]` | Returns up to one current member record for the caller. |
| `GET /my/org-session` | — | `OrganizationSession` | Resolves the caller's default organization and personal Scope from active membership. |
| `PUT /my/account-token` | `{token_digest}` | `204` | Authenticates with the current account token and replaces the stored digest. |
| `GET /my/org-membership-requests` | — | `MembershipRequest[]` | Lists pending invitations addressed to the caller. |
| `POST /my/org-membership-requests/{slug}/accept` | — | `204` | Accepts the caller's own pending invitation. |
| `POST /my/org-membership-requests/{slug}/reject` | — | `204` | Rejects the caller's own pending invitation. |

### Team and project endpoints

These endpoints manage assignments and discovery only; memory reads and writes continue to use the existing Scope API.
`team_id` and `project_id` are opaque IDs within the organization.

| Method and path | JSON request body | Success response | Behavior |
| --- | --- | --- | --- |
| `POST /orgs/{slug}/teams` | `{name}` | `201 Team` | Active administrators create a team and its dedicated Scope. |
| `GET /orgs/{slug}/teams` | — | `Team[]` | Administrators list all teams; other active members receive only their own team. |
| `PUT /orgs/{slug}/members/{member_id}/team` | `{team_id: ID or null}` | `204` | Active administrators set an active member's team (`null` clears assignment); unknown or foreign teams return `404`. |
| `POST /orgs/{slug}/projects` | `{name}` | `201 Project` | Active administrators create a project and its dedicated Scope. |
| `GET /orgs/{slug}/projects` | — | `Project[]` | Administrators list project metadata; other active members receive only projects they can read. |

### Response schemas and error codes

Unless noted otherwise, all fields are non-null strings. `Member.account_id` and `Member.team_id` are nullable.

| Type | JSON fields |
| --- | --- |
| `Organization` | `name, member_count, state, created_at, updated_at`. `member_count` is an integer counting all member records in the organization, including pending invitations. |
| `Member` | `id, account_id, account_name, account_email, account_avatar_url, org_slug, org_name, org_state, member_kind, state, team_id, created_at, updated_at`. |
| `MembershipRequest` | `org_name, org_slug, account_id, state, created_at, updated_at`. |
| `OrganizationBootstrapResponse` | `org_slug, invitation_code`. Uses `Cache-Control: no-store`. |
| `OrganizationSession` | `org_slug, personal_scope_id`. Registration responses use `Cache-Control: no-store`. |
| `InviteOrganizationMemberResponse` | `invitation_code` (string for an unregistered email, `null` for an existing account). Uses `Cache-Control: no-store`. |
| `MemberKind` | `value` (`admin` or `collaborator`). |
| `Team` | `team_id, name, scope_id`. |
| `Project` | `project_id, name, scope_id`. |

Members discover Scopes they are authorized to access (including their personal Scope) through the existing
`POST /v1/access/resources/list` endpoint.

Errors use the existing PowerContext HTTP error format: `400` for invalid parameters, `401` for missing or invalid
authentication, `403` for insufficient permissions or invalid/expired/revoked invitation codes, and `404` for a missing
organization, member, team, or pending invitation addressed to the caller. Conflicts return `409`: issuing or first
redeeming an unassociated bootstrap code when an organization already exists, re-inviting an active member, registering
an account that already exists, or rotating to a digest that matches the current token, another account's token, or a
known deployment credential.

## New tables and schema

The first version adds the following 7 tables in one shared database migration without altering existing tables. IDs are
opaque strings, timestamps use UTC RFC 3339 strings, and columns are non-null by default (`?` marks nullable columns).
SQLite and OceanBase (MySQL-compatible mode) map the physical column types respectively.

| Table | Columns | Keys, indexes, and constraints |
| --- | --- | --- |
| `pc_organizations` | `org_id, singleton, deployment_id, invitation_key_id, slug, name, state, creator_id, created_at, updated_at` | Primary key `org_id`; unique `slug`; unique `singleton` checked to equal `1` (at most one organization row per database in v1); `state` in `initializing / active / removed`; stores `deployment_id` and `invitation_key_id` for cross-replica consistency checks. |
| `pc_organization_accounts` | `account_id, invited_email, name, token_digest, created_at` | Primary key `account_id` (maps to Server `PrincipalRef`); unique `invited_email` and unique `token_digest` (SHA-256 hex digest). Stores only self-service accounts created with an invitation code. |
| `pc_organization_members` | `member_id, org_id, account_id?, invite_email, kind, state, invited_at?, created_at, updated_at, team_id?, personal_scope_id?` | Primary key `member_id`; foreign keys `org_id -> pc_organizations(org_id)`, `(org_id, team_id) -> pc_teams(org_id, team_id)`, `personal_scope_id -> pc_scopes(scope_id)`; unique `(org_id, account_id)` and unique `personal_scope_id`; indexes on `account_id`, `(org_id, invite_email)`, and `(org_id, team_id)`; checks `kind` in `admin / collaborator`, `state` in `invited / active / rejected / expired`, and non-null `account_id` and `personal_scope_id` whenever `state = 'active'`. `account_id` has no foreign key to `pc_organization_accounts` so external identity provider accounts remain compatible. |
| `pc_invitation_codes` | `invitation_id, code, email, org_id?, member_id?, org_name?, org_slug?, member_kind, expire_seconds, created_at, used_at?, deleted_at?` | Primary key `invitation_id`; unique `code` (SHA-256 digest of the issued code); nullable foreign key `org_id -> pc_organizations(org_id)`; index on `(org_id, member_id)`; checks that bootstrap and organization codes are mutually exclusive (a bootstrap code has null `org_id`, non-null `org_name` and `org_slug`, and `member_kind = 'admin'`, and keeps null `org_id` after redemption; an organization code has non-null `org_id` and `member_id` with null `org_name` and `org_slug`), and requires non-null `member_id` once consumed. `member_id` has no foreign key so consumption receipts survive member removal. |
| `pc_teams` | `org_id, team_id, name, scope_id` | Primary key `(org_id, team_id)`; unique `scope_id`; foreign keys `org_id -> pc_organizations(org_id)` and `scope_id -> pc_scopes(scope_id)`. |
| `pc_projects` | `org_id, project_id, name, scope_id` | Primary key `(org_id, project_id)`; unique `scope_id`; foreign keys `org_id -> pc_organizations(org_id)` and `scope_id -> pc_scopes(scope_id)`. Stores no `team_id`; project participation reuses existing Scope Access bindings. |
| `pc_organization_scope_owners` | `scope_id, org_id, owner_kind, owner_id` | Primary key `scope_id`; unique `(org_id, owner_kind, owner_id)`; foreign keys `scope_id -> pc_scopes(scope_id)` and `org_id -> pc_organizations(org_id)`; checks `owner_kind` in `team / project / personal`. Written in the same transaction as managed Scope allocation so each Scope belongs to at most one organization entity, and used directly by data-plane authorization, background processing, and portable archives to verify ownership. |

## Authentication, permissions, and memory access

### Bearer authentication and three authorization layers

Protected requests first resolve the Bearer token to a Principal through the Authentication Provider, then evaluate
permissions by operation kind:

```text
Authorization: Bearer <token>
  -> Authenticate
       +-- Invalid credential -> 401
       +-- Valid credential   -> Resolve Principal
            +-- Deployment admin operation -> Check server.admin
            +-- Organization operation ----> Check active membership and org role
            +-- Managed Scope operation ---> Check organization ownership, active membership,
                                              and permission for the target Scope and action
```

An account provides identity. Deployment permissions, organization roles, and Scope data-plane permissions are three
independent layers:

```text
Account
  +-- Server Access binding   -> server.admin
  +-- Organization membership -> admin | collaborator
  +-- Scope Access bindings   -> permissions on specific Scopes
```

| Identity or role | Responsibilities and boundary |
| --- | --- |
| Deployment administrator `server.admin` | Manages the Server deployment and issues empty-database bootstrap codes across replicas sharing the deployment identifier. When `POWERCONTEXT_SERVER_AUTH_TOKEN` is used for compatibility auth, the static token resolves to the service Principal `server-token` with this role; it does not confer organization membership and cannot access organization-managed Scopes over HTTP. |
| Organization administrator `admin` | Manages the organization, roster, invitations, teams, and project metadata. Granted to the registrant who creates the organization; this role does not itself grant read access to any memory. |
| Organization member `collaborator` | Participates as an active member and accesses memory according to Scope Access grants. |

In a self-hosted initial setup, the same person can hold both deployment and organization administrator roles; inviting
another organization administrator grants only the organization role. An organization supports multiple administrators:
an administrator can invite a new administrator directly or promote an existing member via member role editing, and
hand off organization administration by having the new administrator demote or remove the previous one
(administrators cannot edit or remove themselves). Before the handoff, use Access to grant the new administrator
`scope.admin` on each Scope they will manage. Accounts created with invitation codes authenticate against their
credential digest in the shared database. See [Server configuration](../docs/operate/configuration.md).

### Organization operations and Scope authorization

The route `slug` resolves the target organization. Reading organization details requires active membership; editing the
organization or managing the roster requires an active organization administrator:

```text
Authenticated account + organization slug
  -> Resolve organization ID
  -> Find membership for (account, org)
       +-- not active -> deny
       +-- active     -> read allowed
                           +-- admin role -> edit allowed
```

Organization-managed Scopes reuse existing Access endpoints to create, replace, and revoke bindings, with organization
eligibility checks applied:

- Organization administrators can grant team Scope roles only to active members of that team (`scope.admin` may also be
  granted to another active organization administrator) and project Scope roles only to active members of the
  organization, while still satisfying existing Access management permissions.
- An administrator who creates a team or project receives `scope.admin` on its Scope; per existing role definitions,
  `scope.admin` does not imply `scope.read`.
- When a member is activated, existing Access grants `scope.contributor` on their personal Scope and publishes it with
  the member record.
- Sources and Artifact revisions remain owned by their Scope. Product organizations and the RFC 1345 `Organization
  Parent` edge do not substitute for each other's authorization.

### Access behavior for memory

- **Team.** Moving teams updates only the member's team assignment and keeps existing project bindings intact. Leaving a
  team immediately blocks access to that team's memory (which requires both current team assignment and the requested
  Scope permission).
- **Project.** Eligible organization members can hold bindings on multiple project Scopes. Each memory operation targets
  a single explicitly selected project and checks permissions for that operation and target.
- **Personal.** The data plane allows only the active owning member to perform operations authorized by Access in their
  personal Scope.
- **Member removal.** Organization Scope bindings for the member are revoked before the roster record is deleted. Once
  deletion commits, the membership check immediately denies access even if other resource bindings remain. Removal does
  not migrate memory or change Scope ownership; rejoining later requires new project grants.
- **Enforcement boundary.** An active organization, active membership, and the requested Scope permission must all hold.
  This check applies to reads, writes, discovery, and Prepare Context Scope candidates. Context References do not bypass
  authorization, and managing the organization, roster, or project metadata does not grant memory reads.

## Background processing and portable archives

Server background processing runs under a configured service identity and checks its current Access grant on the target
Scope. For a managed Scope, it also verifies the Scope's organization and ownership. When a background service identity
is configured, allocating a managed Scope grants it `scope.contributor` in the same transaction. HTTP requests sent by
a service identity follow the same organization eligibility rules as other HTTP requests.

Historical portable archives recorded the organization ID, owner kind, and owner ID for each managed Scope. Restore
required the target database to already have the same Scope, organization, and ownership. Current releases have retired
those commands. Finish an interrupted restore with the compatible PowerContext version that started it; see
[database migrations](../docs/operate/database-migrations.md). Restoring the organization catalog itself uses native
database recovery.

# Drawbacks

Hosting multiple organizations in the first version requires separate logical databases and Server deployment contexts,
which increases operational overhead (a single organization can still scale horizontally by adding Server replicas).

# Rationale and alternatives

One organization per logical database already supports multi-team and multi-project collaboration while avoiding
request-level organization routing and tenant isolation of existing global state in the first version. Hosting multiple
organizations in one service requires resolving the organization per request, isolating members, discovery, background
jobs, and cross-resource references, and verifying that target teams, projects, and personal Scopes belong to the same
organization. Personal Scopes are keyed by organization and member so one person can have separate personal Scopes in
different organizations. Adding an organization-level Scope depends on whether organization-wide shared memory is needed.

# Prior art

[RFC 1345](1345_scope_organization_and_agent_integration.md) defines Scope ownership of persistent memory. Server Access
already evaluates operation permissions on Scope resources.

# Unresolved questions

- **Converting existing standalone Scopes and handling retained personal Scopes.** The first version does not convert
  existing standalone Scopes into managed Scopes. Conversion requires users to understand existing Scope relationships
  and introduces parent-child constraints (for example, a child Scope cannot become a top-level managed Scope on its
  own, or requires its parent Scope to be converted first), which adds substantial complexity. That lifecycle, together
  with handling retained personal Scopes after a member leaves, is deferred.
- **Using a managed Scope as a parent of other Scopes.** The first version forbids setting `parent_scope_id` on a
  managed Scope, while whether other Scopes may reference a managed Scope as their `parent_scope_id`—and how
  organization ownership and inheritance constraints apply to child Scopes—remains open for follow-up evaluation.
- **Multi-team membership and team-scoped management roles.** The first version limits each member to 0 or 1 team;
  supporting multiple teams per member and adding team-scoped management roles beyond organization administrators are
  left to future work.
- **Cleanup of residual bindings on team move and demotion.** Whether moving teams should proactively clean up old team
  Scope bindings, and whether demoting an administrator to a collaborator should revoke existing `scope.admin` bindings
  on managed Scopes, needs to be settled when refining those flows.
- **Account-and-password sign-in and non-Dashboard client UX.** A convenient account-and-password authentication system,
  recovery after complete Bearer token loss, and organization session resolution and default Scope selection for
  non-Dashboard clients (CLI, Desktop, agent plugins, MCP, and Gateway) are left to future work.

# Future possibilities

A single service can later host multiple organizations by reusing the `org_id`-scoped data model and stable IDs while
adding request-level organization resolution, standalone Scope isolation, and background job isolation.
