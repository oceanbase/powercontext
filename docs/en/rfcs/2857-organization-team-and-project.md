---
title: "RFC 2857: PowerContext Organizations, Teams, and Projects"
description: "Define how organizations, teams, and projects relate, and describe the data structures, interfaces, and permissions needed to manage an organization."
---

- Proposal Name: `organization_team_and_project`
- Start Date: 2026-11-26
- RFC PR: [oceanbase/powercontext#2857](https://github.com/oceanbase/powercontext/pull/2857)

# Summary

This RFC defines the PowerContext model for organizations, teams, members, and projects. Organizations directly own teams
and projects. Teams manage members, and a member can participate in multiple projects within the same organization. In
the first version, each shared database serves one organization and can be used by multiple Servers. People using
PowerContext independently manage their own memory through the same Server and Scope interfaces.

# Motivation

Organizations need to manage membership and team rosters in one place. Team and project boundaries support different
working relationships. Moving to another team should leave a member's existing project participation intact. An
organization should be able to scale by adding Server instances while keeping membership, projects, and authorization
consistent.

# Guide-level explanation

## Deploy PowerContext for yourself

In an empty deployment, Mei uses the deployment administrator credential to request a signup code with no
associated organization. She redeems it to create her account and default organization, and becomes its first
administrator. She can organize notes in her personal Scope and add teams and projects as needed. Scopes in
existing deployments can still be used as before.

## Join an organization

The organization gives administrators a place to admit users and manage membership. An administrator invites Mei by
email address. If Mei already has an account, she can accept the pending invitation. If she has yet to create an
account, the administrator shares an invitation code associated with the organization. Mei joins that organization
when she signs up. The pending invitation appears in the roster. Mei can begin working in the organization once her
membership becomes active.

## Create teams and assign project members

An administrator creates the Platform team and two projects, Search and Import. The team roster records which team Mei
belongs to. The organization owns both projects directly, and the administrator gives Mei access to each one separately.
Chen can join the same Platform team and participate only in Search.

```text
Organization
  +-- Platform team ---- roster: Mei, Chen
  +-- Search project --- participants: Mei, Chen
  +-- Import project --- participant: Mei
```

Mei can open either project, and Chen can open Search with the permissions he received. When Mei looks up or records a
decision in Search, project memory is one of the use cases. The detailed design describes the corresponding Scopes and
access rules.

## Move teams, leave a project, and remove a member

If Mei moves from Platform to another team, the administrator only needs to update her team assignment. She loses
access to Platform's team memory and keeps her existing project permissions. If Mei finishes her work on Import, the
administrator can revoke her access to that project separately. Removing Mei from the organization ends her access to its
teams and projects. Existing project materials stay in the original projects.

| Administrator action | Mei's team assignment | Mei's project access |
| --- | --- | --- |
| Move Mei to another team | Switches to the new team | Keeps access to Search and Import |
| Revoke Mei's access to Import | Keeps her current team | Keeps access to Search |
| Remove Mei from the organization | Clears her team assignment | Ends access to projects in the organization |

## Serve one organization from multiple Servers

An operator can add a second Server to serve the same organization. Both Servers share one OceanBase logical database.
Users see the same roster, projects, and authorization decisions from either Server. An administrator can issue an
invitation on one Server, and Mei can accept it on the other.

# Reference-level explanation

## Organization creation and account signup

Organization creation and account signup are separate actions that can complete together on first signup.
Signup requires a valid invitation code. **The code's organization association determines whether the user joins an
existing organization or creates a default organization.** A code associated with an organization admits the user
to that organization with the invited role. A deployment administrator issues a code with no organization association
as bootstrap authority for an empty database. The registrant redeems it to create the organization and becomes its
first administrator. The first version supports one organization per logical database. Once it exists, new accounts
join through invitations from that organization.

```text
Register with a valid invitation code -> Create account
  |
  +-- Code has org ID    -> Join that org with the invited role
  +-- Code has no org ID -> Create default org and join as org admin

Both paths -> Activate membership -> Allocate personal Scope -> Consume code -> First session
```

The account, credential digest, organization record if one is created, consumed code, membership, personal Scope,
and Access binding are committed together. A retry with the same code and digest reuses the signup result while the
credential digest is current.
The client generates and saves a random Bearer token and submits its SHA-256 digest with the code. Subsequent
requests use the token through existing Server Bearer authentication. An existing account accepts its own pending
invitation through the organization API to establish or activate membership and receive a personal Scope.

The system makes the organization just joined or created the account's default organization. The first version has
one organization per database, so the default is derived from the active membership record without storing an
additional field on the account. The client selects the member's personal Scope
in their first organization session. The deployment default Scope, existing bindings, and data are preserved.

When signing in again, the client calls `GET /v1/my/org-session` with the saved Bearer token to resolve the default
organization and personal Scope from the current active membership. Subsequent requests use the same token.

An account can call `PUT /v1/my/account-token` with its current token and the SHA-256 digest of a fresh random
token. The client saves the candidate separately before sending the request, then switches credentials after
confirming the outcome. In one shared database transaction, the Server verifies the current digest still belongs to
the caller and replaces it. At most one concurrent replacement succeeds. After commit, subsequent authentication
on every replica requires the new token. The account ID, membership, and Scope grants remain intact. If the
response is lost, the client can call `GET /v1/access/me` with the new token to verify its account identity.
Static deployment tokens and external credentials are managed through their respective configuration or provider.
Recovering an account after credential loss requires a separate flow.

Subsequent Scope selection follows the order in [RFC 1345](1345_scope_organization_and_agent_integration.md) of
explicit selection, persisted binding, and configured default Scope. Resolving the default organization or selecting a
Scope leaves read and write permissions subject to authorization.

## Organization boundary and shared database

The first version supports at most one organization per **logical database**. Multiple Servers can connect to the same
logical database on an OceanBase instance and serve the organization together. Server replicas share the deployment
identity, accounts, credential digests, organization record, members, teams, projects, Scopes, and Access bindings.
Servers connected to different logical databases on the same physical instance use the configuration and data of
their respective logical databases.

```text
Server A ----+
            +--> OceanBase logical database --> Organization
Server B ----+                                  +-- Teams
                                                +-- Projects
```

A deployment administrator issues the organization bootstrap code through the shared database. At redemption,
the transaction and uniqueness constraints allow concurrent signups to create at most one organization.
Retrying a successful redemption with the same code and credential digest returns its result. A configuration
mismatch rejects redemption.
Replicas read organization and role state from the shared database and use the same Access deployment identifier and
identity mapping. The identity of a replica process is excluded from organization, member, and Scope keys. A request
from the same account uses the same organization member record through either replica. Invitation code consumption,
member changes, and Scope allocation rely on shared database transactions and constraints. Replicas must use current
state to authorize requests. Once a member or role revocation commits, subsequent authorization on any replica must
see it. Migration is coordinated once per logical database using the existing
[shared database migration process](../docs/operate/database-migrations.md).

The account's default organization is resolved from its sole active membership in the deployment. The first version
derives this value and needs no switch endpoint. The organization slug in a route must identify the deployment's
organization. Persistence keys, queries, and authorization still use `org_id` explicitly. Teams and projects are
resolved within the organization, and members are identified by `(org_id, account_id)`. Account identity, the Access
deployment identifier, and the organization ID are stored separately. A future version can resolve the organization per
request and verify the account's membership in that organization. Existing organization IDs, records, and Scope IDs
keep their identities. Before serving multiple organizations, existing standalone Scopes, database queries, background
jobs, and other shared state need organization isolation. Existing standalone Scopes keep their current access paths in
the first version. Access to an organization-managed Scope must be denied if its ownership cannot be verified.

Shared database acceptance uses two Servers with the same deployment identifier. After creating a team and project on A,
B should discover the same IDs. Accepting an invitation through either replica should produce one member record and one
personal Scope. After A revokes permissions, the next request on B should be denied. After restarting B, it should
still resolve the same organization and Scopes.

## Use case for team, project, and personal memory

| Level | Scope allocation | Purpose |
| --- | --- | --- |
| Organization | No organization-level Scope in the first version | Manage accounts, members, teams, and projects. |
| Team | Allocate a Scope for each team | Store memory needed for the team's ongoing work. |
| Project | Allocate a Scope for each project | Store project memory for members of the organization who participate in the project. |
| Personal | Allocate a personal Scope for each member | Store personal memory. Read access is authorized separately from team or project relationships. |

```text
PowerContext Server
  +-- Organization
      +-- Platform team  ------> Team Scope
      +-- Search project ------> Project Scope
      +-- Mei ----------------> Personal Scope
```

Team, project, and personal Scopes each own their memory. Read and write permissions are checked independently of team
assignment, project participation, or Scope selection. Organization and member state determine whether the subject is
eligible to access this deployment. The target Scope and requested operation still require authorization.

## Data structures and constraints

The table below defines the first version's logical SQL schema. Each backend can map the physical types. IDs are
opaque strings, timestamps use UTC, and fields are non-null by default. A `?` marks a nullable field. Account IDs
identify Server `PrincipalRef` values. Self-service accounts use a shared database record and one Bearer credential digest.

| Table | Columns | Keys and constraints |
| --- | --- | --- |
| `pc_organizations` | `org_id, slug, name, state, creator_id, created_at, updated_at` | Primary key `org_id`. Unique `slug`. At most one row per database. Created when the first registrant redeems a code with no organization association. `creator_id` is the registrant's account ID. States are `initializing / active / removed`. |
| `pc_organization_accounts` | `account_id, invited_email, name, token_digest, created_at` | Primary key `account_id`. Unique invited email and token digest. The email records the administrator's invitation address. |
| `pc_organization_members` | `member_id, org_id, account_id?, invite_email, kind, state, invited_at?, created_at, updated_at, team_id?, personal_scope_id?` | Primary key `member_id` and foreign key `org_id`. Unique `(org_id, account_id)` once the account is bound. Indexes on `account_id` and `(org_id, invite_email)`. An active member must have an account and a personal Scope. |
| `pc_invitation_codes` | `invitation_id, code, email, org_id?, member_id?, org_name?, org_slug?, member_kind, expire_seconds, created_at, used_at?, deleted_at?` | Primary key `invitation_id`, unique `code`, and nullable foreign key `org_id`. An associated code points to the target organization and membership invitation. A code with no organization association records the future organization's name and slug and records the member ID upon redemption. |
| `pc_teams` | `org_id, team_id, name, scope_id` | Primary key `(org_id, team_id)` and foreign key `org_id`. Unique `scope_id`. |
| `pc_projects` | `org_id, project_id, name, scope_id` | Primary key `(org_id, project_id)` and foreign key `org_id`. Unique `scope_id`. |

The organization association is set when a code is issued. A code issued with a null `org_id` keeps that value
after redemption.

A member's `kind` is `admin` or `collaborator`, and their `state` is `invited / active / rejected / expired`.
The first version uses a nullable `team_id` on the member row for the primary team. The composite foreign key
`(org_id, team_id)` keeps the assignment within the organization. Project records use only `org_id` for organizational
ownership. In the first memory use case, existing direct user role bindings on a project's Scope provide the entire
project membership model.

Each team, project, and active member has its own Scope allocated through the existing Scope creation flow.
`personal_scope_id` is unique in the member table. All three types of binding reference existing Scope records.
The first version allocates new Scopes to these entities, and a Scope can only be assigned to one entity.
The Scope and its ownership record are published together. A Scope whose creation is incomplete stays out of all
discovery endpoints.

## Invitations and membership state

A deployment administrator issues a code with no organization association in an empty database. An organization
administrator issues a signup code associated with the current organization. The first administrator and subsequent
new accounts redeem their invitations through the same signup endpoint.

```text
Invite a registered account --> pending membership --> accept / reject
Invite an unregistered email -> pending membership + signup code
                             -> administrator shares code
                             -> signup joins organization
```

Redeeming an unassociated code publishes the organization together with the creator's member record and personal
Scope. An associated code requires an existing, active target organization. Existing accounts only act on pending
records bound to their own identity. Acceptance makes the member active, and rejection marks the record as rejected.
An invitation code must be unused, unrevoked, and within its seven-day lifetime. A new account inherits the email
address assigned by the administrator. If an account is provisioned separately after the code was issued, the
administrator can reissue the invitation to bind it to that account for acceptance. Consuming the code and activating
membership must succeed together. Retries and concurrent acceptance must avoid duplicate members and personal Scopes.
Removing a member deletes the membership. Removing an unregistered invitee
also revokes registration codes for that organization and email.

## HTTP API

The following paths are relative to `/v1`. Registration uses the invitation code as authorization. Other paths require
Bearer authentication. The path parameter `slug` is the
organization slug, and `member_id` is the ID of a member record in the organization. JSON uses lower snake case field
names. A successful object or array response returns `200`. An empty array indicates no records, and `204` has no
response body. A `?` marks an optional request field.

| Method and path | JSON request body | Success response | Behavior |
| --- | --- | --- | --- |
| `POST /org-bootstrap` | `{email, name, slug}` | `200 OrganizationBootstrapResponse` | A deployment administrator issues a code with no organization association in an empty database. |
| `POST /org-registration` | `{invitation_code, token_digest, name?}` | `200 OrganizationSession` | Create an account. Use the code's association to join an existing organization or create a default one, and activate membership. |
| `GET /orgs/{slug}` | `—` | `Organization` | Active members read organization details. |
| `POST /orgs/{slug}/edit` | `{name?, slug?}` | `204` | Administrators update the supplied fields. |
| `GET /orgs/{slug}/members` | `—` | `Member[]` | Active organization administrators list the full roster and invitation states. |
| `GET /orgs/{slug}/member-kinds` | `—` | `MemberKind[]` | Returns the fixed role options. |
| `POST /orgs/{slug}/members/invite` | `{email, org_member_kind}` | `200 InviteOrganizationMemberResponse` | Administrators invite an existing account or unregistered email. |
| `POST /orgs/{slug}/members/{member_id}/edit` | `{member_kind}` | `204` | Administrators change another member's role. |
| `DELETE /orgs/{slug}/members/{member_id}` | `—` | `204` | Administrators remove another member or cancel an invitation. |
| `GET /my/orgs` | `—` | `Member[]` | Returns up to one current member record for the caller. |
| `GET /my/org-session` | `—` | `OrganizationSession` | Resolves the caller's default organization and personal Scope from active membership. |
| `PUT /my/account-token` | `{token_digest}` | `204` | Authenticates with the current account token and replaces its stored digest. |
| `GET /my/org-membership-requests` | `—` | `MembershipRequest[]` | Lists pending invitations addressed to the caller. |
| `POST /my/org-membership-requests/{slug}/accept` | `—` | `204` | Accepts the caller's own pending invitation. |
| `POST /my/org-membership-requests/{slug}/reject` | `—` | `204` | Rejects the caller's own pending invitation. |

Timestamps in the response structures below are RFC 3339 strings. IDs, names, emails, roles, and states are strings.
A `null` value for `account_id` indicates an invitee whose account has yet to be bound.

| Type | JSON fields |
| --- | --- |
| `Organization` | `name, member_count, state, created_at, updated_at`. The integer `member_count` counts the organization's member records, including pending invitations. |
| `Member` | `id, account_id, account_name, account_email, account_avatar_url, org_slug, org_name, org_state, member_kind, state, created_at, updated_at`. |
| `MembershipRequest` | `org_name, org_slug, account_id, state, created_at, updated_at`. |
| `OrganizationBootstrapResponse` | `org_slug, invitation_code`. The slug is for the organization to be created. |
| `OrganizationSession` | `org_slug, personal_scope_id`. |
| `InviteOrganizationMemberResponse` | `invitation_code` is a string for an unregistered email or `null` for an existing account. The response uses `Cache-Control: no-store`. |
| `MemberKind` | `value`, either `admin` or `collaborator`. |

Invalid parameters return `400`, missing authentication returns `401`, and insufficient permissions return `403`.
A missing target organization, member, or pending invitation addressed to the caller returns `404`. An invalid,
expired, or revoked registration code returns `403`. Inviting an active member again or registering an account
that already exists returns `409`. Rotation also returns `409` if the replacement matches the current token,
another account's token, or a known deployment credential. Errors use the existing PowerContext HTTP error format.
Issuing or first redeeming a code with no organization association returns `409` if the database already has an
organization. The first version needs no organization switch endpoint. Memory operations use the existing Scope API.

### Team and project management interfaces

These interfaces manage only assignments and discovery. Memory for projects, teams, and individuals still uses the
existing Scope API. The `team_id` and `project_id` values used in these routes are opaque IDs within the deployment's
organization.

| Method and path | JSON request body | Success response | Behavior |
| --- | --- | --- | --- |
| `POST /orgs/{slug}/teams` | `{name}` | `201 Team` | Administrators create a team and its dedicated Scope. |
| `GET /orgs/{slug}/teams` | — | `Team[]` | Administrators list teams to manage rosters. Other active members discover only their own team. |
| `PUT /orgs/{slug}/members/{member_id}/team` | `{team_id: ID or null}` | `204` | Administrators set an active member's team. `null` clears the assignment. An unknown team or one from another organization returns `404`. |
| `POST /orgs/{slug}/projects` | `{name}` | `201 Project` | Administrators create a project and its dedicated Scope. |
| `GET /orgs/{slug}/projects` | — | `Project[]` | Administrators can manage project metadata. Other active members discover only the projects they have permission to read. |

`Team` returns `team_id, name, scope_id`, and `Project` returns `project_id, name, scope_id`.
All of those fields are non-null strings. The `Member` response adds a nullable `team_id`. Members can discover
Scopes they are authorized to access, including their organization-assigned personal Scope, through the existing
`POST /v1/access/resources/list` endpoint. A caller who can manage project metadata must still pass the data-plane
check to read the project's memory.

## RBAC, attribute checks, and existing Scope permissions

### Bearer authentication and authorization

**A Bearer token identifies the caller.** For protected requests, the Server first resolves the credential to a
Principal through its Authentication Provider, then checks deployment, organization, or Scope permissions for the
requested operation and target resource.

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

When `POWERCONTEXT_SERVER_AUTH_TOKEN` is used for compatibility authentication, the static token resolves to a fixed
service Principal, `server-token`. The Server initializes deployment administrator permissions for that Principal,
and callers who use the same credential share that identity. Organization collaboration uses account-level tokens.
The Server resolves them to individual user Principals through its Authentication Provider and checks permissions
through existing Access. For accounts registered with an invitation code, the provider uses the credential digest
in the shared database. See [Server configuration](../docs/operate/configuration.md).

### Deployment administrators, organization administrators, and members

The account provides identity. Server Access, organization membership, and Scope Access record three independent layers
of authorization.

```text
Account
  +-- Server Access binding -> server.admin
  +-- Organization membership -> admin | collaborator
  +-- Scope Access bindings -> permissions on specific Scopes
```

| Identity or role | Responsibilities |
| --- | --- |
| Deployment administrator `server.admin` | Manage the Server deployment and issue organization bootstrap codes. Its authority covers the deployment identifier shared by its Server replicas. |
| Organization administrator `admin` | Manage the organization, membership invitations, team rosters, and projects. The registrant who creates the organization receives this role. |
| Organization member `collaborator` | Participate as an active member and use projects and memory according to the corresponding Scope authorizations. |

The same person can hold both deployment and organization administrator permissions when setting up their own
deployment. Inviting another organization administrator grants an organization role on that person's membership.
Reading team, project, and personal memory still requires authorization on the target Scope.

### Organization operations and Scope authorization

Active collaborators and administrators can read organization details. Editing the organization requires an active
administrator. The role determines the available operations. Authorization checks the account, target organization, and
member state. The slug in the route resolves the target organization.

```text
Authenticated account + organization slug
                    |
                    v
          Resolve organization ID
                    |
                    v
     Find membership for account + org
                    |
             active membership?
              /             \
            no               yes
           deny         read allowed
                              |
                        admin role?
                              |
                        yes: edit allowed
```

Server Access still evaluates existing PowerContext operations such as `scope.read` and `scope.contribute`.
Sources and Artifact revisions still belong to their Scope. The product organization manages membership. The Scope
`Organization Parent` organizes Scopes, and the parent relationship leaves read access subject to authorization.
[RFC 1345](1345_scope_organization_and_agent_integration.md)

Organization-managed Scopes use existing Access endpoints to create, replace, and revoke bindings.
Organization administrators can grant team Scope roles only to active members of the current team and project Scope
roles only to active members of the current organization. Grants must also satisfy existing Access management
permissions. An administrator who creates a team or project receives `scope.admin` for its Scope. Reading still
requires `scope.read`. When the initial member or a new member is activated, existing Access grants that member
`scope.contributor` for their personal Scope and publishes the binding with the member record.

## Access behavior for memory

- **Team.** An administrator creates a team and allocates a team Scope. Administrators can add active members to a
  team, remove them, or move them to another team. Moving teams updates only the team field on the organization
  member row. Existing project bindings are preserved. Team memory requires current team assignment and permission
  for the requested operation on its Scope.
- **Project.** An administrator creates a project and its Scope in the current organization. Eligible organization
  members can receive roles on multiple project Scopes through existing Access. Each memory operation uses a
  single, explicitly selected project. Scope authorization is evaluated for that operation and target.
- **Personal.** The initial administrator and each approved member receive a personal Scope, published when their
  membership becomes active. The data plane allows only the member to perform operations that Access authorizes in
  their personal Scope.
- **Member removal.** Revoke the member's Scope bindings in the organization before deleting the roster record.
  Once deletion takes effect, the membership check immediately denies subsequent access even if other resource bindings
  exist. Memory stays in its original Scope, and existing Scope ownership is preserved. A member who later rejoins
  needs new project permissions.
- **Access boundary.** The organization and member must both be active, and the operation must be authorized on the
  Scope. This check applies to reads, writes, discovery, and the Scope candidates considered by Prepare Context.
  Context References still require authorization. Managing the organization or roster leaves memory reads subject to
  the same permission check.

## Background processing and portable archives

Server background processing uses a configured service identity and checks its current Access grant on the Scope.
For a managed Scope it also verifies the Scope's organization and ownership. Requests from a service identity over
HTTP follow the same organization eligibility rules as other HTTP requests.

A portable archive records the organization ID, owner kind, and owner ID for each managed Scope. Restore requires
the target database to have the same Scope, organization, and ownership. Use native database recovery to restore
the organization catalog itself. See [Portable archives](../docs/operate/portable-archive.md).

# Drawbacks

Hosting multiple organizations in the first version requires separate logical databases and Server deployment
contexts, which increases operational cost. A single organization can still add Server replicas.

# Rationale and alternatives

One organization per shared database supports multiple teams and projects within an organization and simplifies how
accounts select an organization. Hosting multiple organizations in one service requires resolving the organization on
each request, isolating member and discovery operations by organization, and checking that the target team, project,
personal Scope, and referenced resources all belong to that organization. Personal Scopes are identified by organization
and member, so the same person can have a separate personal Scope in each organization. Whether to allocate an
organization-level Scope depends on whether organization-wide memory is needed.

# Prior art

[RFC 1345](1345_scope_organization_and_agent_integration.md) defines Scope ownership of persistent memory.
Server Access already evaluates operation permissions on Scope resources.

# Unresolved questions

- Claiming existing standalone Scopes and handling retained personal Scopes after someone leaves the organization need
  separate lifecycle rules.
- The need for team management roles beyond administrators is left to future work.

# Future possibilities

A single service could host multiple organizations by reusing tables keyed by organization and stable IDs, and adding
request-level organization resolution and data isolation.
