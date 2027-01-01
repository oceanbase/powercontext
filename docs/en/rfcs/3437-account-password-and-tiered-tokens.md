---
title: "RFC 3437: Password Authentication for Member Accounts and Tiered Tokens"
description: "Building on the organization model in RFC 2857, this RFC defines the boundaries of member password authentication, server-side interactive sessions, explicitly issued personal access tokens, and system administration tokens, along with the corresponding schema changes."
---

- Proposal Name: `account_password_and_tiered_tokens`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3437](https://github.com/oceanbase/powercontext/pull/3437)

# Summary

This RFC extends member authentication in PowerContext based on the organization, team, and project model defined in [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857).

The proposal separates account identity from authentication credentials. Human members of an organization register and sign in with an email address and password. Browsers stay signed in through opaque sessions that the Server can revoke. For non-interactive access by agents, MCP, the CLI, and Desktop, signed-in members explicitly create named personal access tokens (PATs) with a lifetime, optional scope restrictions, and independent revocation. System administration without a username and password, bootstrapping an empty database, and standalone compatibility mode continue to use a separate static deployment token. Background jobs continue to use separate service principals.

# Motivation

The existing organization model defines resource ownership and the boundaries of Access authorization. Member authentication still relies on one long-lived bearer token per account. The local account table stores a single unique `token_digest`. During registration, users must generate a random token in the browser and copy it somewhere safe. The Dashboard cookie also holds that raw bearer token.

This causes four practical problems for teams in everyday use.

1. **Onboarding and sign-in are counterintuitive.** Members just want to set a password, join the organization, and open the Dashboard. First they must save a random machine credential that has no meaning to them. If the network fails, retrying registration depends on the original token digest.
2. **People and tools share a credential that cannot be revoked per device.** Browser sessions, agents, and the CLI use the same credential. If an agent credential leaks on one machine or a member rotates it through `PUT /v1/my/account-token`, all browsers and other tools lose access together.
3. **The browser cookie is equivalent to a permanent API key.** The existing cookie controls expiration only in the browser. The Server cannot revoke a single session, enforce an idle timeout, or isolate browser sessions from machine API credentials.
4. **Machine credentials have excessive privileges.** A credential given to an agent for one project grants all of the member's account capabilities, including access to other projects. If the member is an administrator, the agent can even manage members or change credentials.

PowerContext clients (HTTP, MCP, CLI, and Desktop) and standalone deployments operated without a username and password still need tokens. Credentials therefore need distinct tiers by purpose while preserving the existing contracts for `PrincipalRef`, organizational relationships, Scope ownership, and Casbin authorization.

# Guide-level explanation

## System administration and standalone use without a username and password

Personal local deployments and headless operations do not require a username and password. Administrators can still use `POWERCONTEXT_SERVER_AUTH_TOKEN` as the deployment administrator (`service:server-token`) to manage instance health, runtime configuration, and standalone Scopes, or call `POST /v1/org-bootstrap` on an empty database to issue the first organization bootstrap code. The static deployment token confers no organization membership or implicit read access to managed organization content.

## Creating the first organization and inviting members

An operator issues a bootstrap code against an empty database and sends Mei a link to join. When Mei opens the link, the page shows the organization name and the invited email address in a read-only field. She enters a display name and password to register. The Server creates her account, password record, default organization, administrator membership, personal Scope, and first browser session. Mei goes straight to her personal workspace without having to generate, copy, or check a box to confirm that she saved a bearer token.

Mei then invites Chen to join the organization.

- If Chen has no account yet, Mei copies the join link from the invitation page and sends it to him. Chen opens the link, sets a password, and is automatically signed in and taken to his personal Scope.
- If Chen already has an account, including one through an external identity provider, the system creates a pending membership invitation directly. Chen signs in as usual and accepts the invitation on the “My organizations” page. The invitation leaves his existing password unchanged.

If the network fails after the Server commits Chen's registration but before his browser receives the response, Chen can simply sign in with the email address and password he just used. He need not retry with the invitation code.

## Everyday sign-in, password changes, and password resets without SMTP

Members sign in to the Dashboard with an email address and password. The Server creates a separate session and issues an `HttpOnly` cookie. Mei can stay signed in on both her office computer and her laptop at home, and sign out of either device individually under “Account security -> Sessions”.

To change her own password, Mei must enter her current password. Once the change succeeds, all other browser sessions expire immediately and her current browser receives a new session. She can choose to revoke all issued PATs at the same time.

Self-hosted deployments often have no email service (SMTP) configured. If Chen forgets his password, an operator verifies his identity and uses the local CLI or a deployment-authorized operations endpoint to issue a single-use recovery link valid for 30 minutes. Once Chen opens the link and sets a new password, all previous browser sessions and PATs become invalid immediately. He must sign in again.

## Issuing personal access tokens for agents, MCP, the CLI, and Desktop

Members keep their sign-in passwords and browser cookies away from agents. After signing in to the Dashboard, Chen opens “Account security -> Access tokens” and creates a separate PAT for each purpose. Here is one example.

```text
Name:                Codex - work laptop
Permission profile:  contribute (read and contribute)
Scope:               Project / Search
Lifetime:            90 days
```

The Server generates a secret beginning with `pc_pat_` and displays it only once on the creation result page. Chen enters it in his host tool, MCP configuration, CLI, or the native system keychain used by Desktop.

If Chen later loses this laptop, he only needs to revoke the `Codex - work laptop` PAT. His browser sessions, Desktop, and agents on other machines remain unaffected. Even if Chen is an organization administrator, the PAT he gives an agent cannot change passwords, create new PATs, invite members, or adjust project access grants.

## Removing a member and revoking access

When Mei removes Chen from the organization, Chen immediately loses his team and project permissions in that organization. In a single-organization deployment, the system also revokes all of Chen's local PATs so that external automation cannot continue using old credentials. Chen's account identity and audit history remain intact. If he receives another invitation later, he can sign in with the same account and accept it.

# Reference-level explanation

## A three-layer model for identity, credentials, and permissions

The central invariant is that **an account is a persistent identity, credentials are replaceable means of authentication, and Access bindings and organization eligibility determine effective permissions**.

```text
                      Account
              PrincipalRef("user", account_id)
                         |
     +-------------------+-------------------+
     |                   |                   |
 Password            Sessions              PATs
 (Argon2id)      (HttpOnly cookie)      (pc_pat_...)
     |                   |                   |
 Human login      Dashboard A/B         Codex / Claude / CLI / Desktop
                         |                   |
                         +---------+---------+
                                   |
                                   v
            AuthenticationResult + CredentialContext
                                   |
                                   v
     Effective Authority = User Access Grants
                         & Org Scope Eligibility
                         & Credential Restrictions
```

| Credential type | Use case | Resolved principal | Storage | Lifetime and boundaries |
| --- | --- | --- | --- | --- |
| Password credential | Member sign-in, reauthentication, and password changes | `user:<account_id>` | Argon2id PHC string in `pc_auth_passwords` | Interactive authentication only. Cannot serve as a bearer token. |
| Interactive session | Browser sign-in to the Dashboard | `user:<account_id>` | `pc_sess_<random>` in a cookie and a SHA-256 digest in the database | Expires after 8 hours of inactivity or 7 days in total. Cannot serve as an API bearer token. |
| Personal access token (PAT) | Agents, MCP, CLI, SDK, Desktop | `user:<account_id>` | `pc_pat_<selector>_<random>` with the selector and SHA-256 digest in the database | Defaults to 90 days (maximum 365 days). Shown once at creation. Administrative operations are prohibited. |
| Recovery link | Account password reset without SMTP | Bound to the target account and `password_version` | SHA-256 digest in the database | Valid for 30 minutes and usable once. Reset revokes all sessions and PATs. |
| Static deployment token | Operations without a username and password, empty database bootstrap, standalone compatibility | `service:server-token` | `POWERCONTEXT_SERVER_AUTH_TOKEN` environment variable | Holds the deployment administrator role without implicit access to managed organization memory. |
| Background service / external IdP | Background workers and custom authentication in embedded deployments | `service:<bg_id>` / external `PrincipalRef` | Trusted background context or storage managed by the external provider | Preserves the existing SPI and directory interfaces. External accounts receive no automatic password. |

The `account_id` remains stable through password changes and resets, PAT issuance and revocation, role changes, removal, and rejoining. The organization, membership, Scope ownership, and Access binding tables continue to reference `PrincipalRef("user", account_id)`. Password and PAT changes require no change to the principal identifier.

## Password authentication and brute-force protection

### Hashing algorithm and password policy

The Server uses the Argon2id implementation in its existing `cryptography>=46,<51` dependency. This adds no third-party password library and introduces no password hashing dependency for SDK-only clients. The initial parameters below require calibration on the target deployment hardware before rollout. The Server also supports transparent parameter upgrades on successful sign-in.

```text
algorithm:   Argon2id (PHC encoding)
memory_cost: 65536 KiB
iterations:  3
lanes:       1
salt:        16 random bytes
output:      32 bytes
```

If the runtime cannot provide Argon2id, startup or readiness checks must fail closed with an explicit error. The Server must never silently fall back to SHA-256 or another fast hash.

The following rules govern password validation and normalization.

- Require 15 to 256 Unicode characters and enforce an explicit UTF-8 byte limit.
- Allow spaces and passphrases. Never trim leading or trailing spaces, fold case, or silently truncate passwords. Impose no character composition rules and never send user passwords to external services for strength checks.
- Normalize sign-in email addresses with `strip().casefold()`. Keep `email_verified_at` nullable. An administrator entering an invited email address does not establish verified ownership of that address.

### Preventing account enumeration and protecting resources

The login endpoint returns the same `401 invalid_credentials` for an unknown email address, an incorrect password, or a disabled account. When the target account does not exist, it performs a dummy Argon2id verification at equivalent cost to avoid obvious differences in response time.

At 64 MiB per computation, Argon2id can quickly exhaust memory under high concurrency. Password verification must meet three engineering constraints.

1. Run all Argon2id computations in a bounded thread pool with a local concurrency semaphore sized to the memory budget.
2. **Never compute Argon2id while holding the organization write lock (`lock_scope_ownership`) or while a database write transaction is open.**
3. Record login and reset attempts atomically in the shared `pc_auth_rate_limits` table before hashing. Derive each rate-limit key by computing a keyed digest of the normalized identifier with a deployment secret. Never persist raw email addresses submitted by attackers. Five consecutive failures for one account within 15 minutes trigger progressive backoff and a `429` response with `Retry-After`. The system never permanently locks the account automatically.

For sign-in and reauthentication, the Server reads the password verifier together with `account_id`, `password_version`, and `session_epoch`, then verifies the password with Argon2id outside the transaction. After verification succeeds, the Server locks the account in a write transaction and checks that it is still `active` and all three values are unchanged. Only then may it issue a session or update `authenticated_at` in the same transaction. If any check fails, it returns `401 invalid_credentials`.

## Server-side interactive sessions and Dashboard authentication boundaries

### Session cookies and revocation across replicas

After successful sign-in or registration, the Server generates a random 256-bit secret `pc_sess_<random>`, persists its SHA-256 digest, and issues the following cookie.

```http
Set-Cookie: __Host-pc_session=<opaque-session-secret>;
            Path=/;
            Secure;
            HttpOnly;
            SameSite=Lax;
            Max-Age=604800
```

Explicitly enabled local development over loopback HTTP uses a distinct host-only cookie name without the `__Host-` prefix. Untrusted forwarding headers must never weaken production cookie attributes.

The shared database is authoritative for session validity. Reads that depend on revocation use a strongly consistent path. The first version does not cache successful credential checks.

```text
account.state == "active"
AND session.revoked_at IS NULL
AND now < session.idle_expires_at
AND now < session.absolute_expires_at
AND session.session_epoch == account.session_epoch
```

The default idle timeout is 8 hours and the absolute lifetime is 7 days. Conditional updates coalesce writes to `last_seen_at` and `idle_expires_at` to at most once every 5 minutes. Sensitive account operations (changing a password, creating a PAT, or revoking sessions or PATs in bulk) require an `authenticated_at` timestamp within the last 10 minutes. After that window, the user must verify the password again through the reauthentication endpoint.

### CSRF protection and changes to request forwarding in `DashboardAPI`

Cookie authentication is available only to Dashboard pages, account security endpoints, and approved first-party APIs. It is never available to MCP transports, remote skill registration, or third-party plugin sandboxes. Every cookie-authenticated write request must pass both checks below.

1. The `Origin` matches the canonical origin.
2. The request supplies a CSRF token bound to the current session through a request header or hidden form field. Frontend scripts must never have access to the raw session cookie value.

`DashboardAPI` (`server/dashboard/api.py`) and `plugin_pages.py` currently use `authentication_headers()` to rewrite the cookie as `Authorization: Bearer` before calling `/v1/*` through in-process ASGI. Adopting opaque sessions requires removing that rewrite at the same time. A **trusted, in-process-only ContextVar delegation bridge** must pass the authenticated `AuthenticationResult` and `CredentialContext` to the destination. It has the same trust boundary as the existing in-process bridge in `server/mcp.py`. External request headers cannot trigger it. The target endpoint retains all Access checks and the audit source identifier.

For standalone compatibility, signing in to the Dashboard with a static deployment token issues a separate compatibility session bound to a fingerprint of the current deployment configuration. The cookie no longer contains the plaintext static token. Rotating that token also invalidates existing browser sessions.

## Personal access tokens (PATs) and two layers of permission enforcement

### Token format and lifecycle

A user creates a PAT through a reauthenticated interactive session. The Server generates a token in the following format.

```text
pc_pat_<public_selector>_<random_256bit>
```

The `selector` is a non-sensitive random prefix used for display in lists and for indexed lookups. The Server returns the complete token only once, in the creation response (`Cache-Control: no-store`). The database stores the `selector` and a SHA-256 digest of the complete token. It never stores the plaintext token.

The default lifetime is 90 days, with a configurable maximum of 365 days. Non-expiring PATs are disabled by default. Self-hosted deployments can explicitly enable them. After successful authentication, the Server conditionally updates `last_used_at` at most once every 15 minutes. This field is for observability only and has no effect on real-time revocation or expiration checks.

A client creating a PAT may supply an `idempotency_key` scoped to the account. In the same transaction that creates the token, the Server stores the SHA-256 digest of the key as `idempotency_digest` and the SHA-256 digest of the creation parameters as `request_digest`. These parameters include the name, description, permission profile, resource mode, sorted and deduplicated `scope_ids`, and requested lifetime. Both digests are `NULL` when the client omits the key.

Concurrent requests and retries with the same key and parameters on the same account create only one PAT. The initial creation returns `201` with the plaintext token. A retry returns `201` with the current metadata for that token and omits the `token` field. Reusing the key with different parameters returns `409 idempotency_conflict`. If the initial response is lost, the user can identify and revoke the token from its metadata and create a replacement with a new key.

### Permission profiles and mandatory enforcement at two layers

A PAT creates no separate Casbin role and never impersonates a `service` principal. It authenticates as its owner, `PrincipalRef("user", account_id)`, and attaches an immutable `CredentialContext` to the request context.

```python
@dataclass(frozen=True, slots=True)
class CredentialContext:
    kind: Literal["session", "pat", "static_bearer", "external"]
    credential_id: str          # session:<id> / pat:<id> / static-bearer / external:<id>
    permission_profile: str | None
    resource_mode: Literal["all_authorized", "selected"] | None
    scope_ids: frozenset[str]
    authenticated_at: datetime | None
```

The first version offers four fixed permission profiles without a free-form policy language.

| Profile | Intended use | Maximum permissions |
| --- | --- | --- |
| `read` | Read-only Desktop, inspection tools, or retrieval tools | Approved read, search, and discovery operations |
| `contribute` | Everyday writes by agents, MCP, and the CLI | `read` plus approved memory writes, contributions, and task submissions |
| `review` | Standalone review tools | Approved review decisions, only if the owner has review permission |
| `workspace` | Compatibility profile for advanced workspace tools | All supported workspace data plane operations, excluding administration |

Even when the owner is an organization administrator, a PAT **must never** change passwords, reauthenticate, manage sessions, create or manage other PATs, bootstrap an organization, administer a deployment, manage organizations, members, or teams, manage Access grants, or register remote credentials.

Two layers enforce PAT restrictions to prevent bypasses through MCP, batch search, pagination, or background jobs.

1. **Layer A (operation admission).** Operation metadata in `openapi/powercontext.yaml` explicitly lists permitted PAT profiles. New operations without annotations deny PAT access by default.
2. **Layer B (resource intersection after resolution).** Intersect canonical `ResourceRef` targets with `CredentialContext.scope_ids` consistently across `AccessControlService` methods `check`, `check_batch`, and `discover_resources`, list pagination and count aggregation, Artifact ownership resolution, the internal MCP bridge, and before enqueueing deferred tasks. Deny a PAT in `selected` mode whenever the operation cannot establish its target resource set.

Before enqueueing a deferred task, the Server checks the PAT permission profile and resource scope and records the original requester and authorized targets. The worker limits execution to those targets and rechecks the original requester’s current grants and organization eligibility at execution time. If the check fails, the worker refuses to execute the task. Revoking a PAT immediately blocks new requests using that token. Revocation does not automatically cancel tasks already in the queue.

In addition, `_context_binding_identity()` naturally receives a distinct, non-sensitive `credential_id` for each session and PAT (`session:<id>` / `pat:<id>`). This isolates bindings across devices and agents using the same account.

## State transitions for registration, password changes, recovery, and member removal

### Registration and recovery after network failure

`POST /v1/org-registration` now accepts `{invitation_code, password, name?}`.

1. Validate input, check rate limits, and compute the Argon2id hash outside the transaction and write lock.
2. Enter the existing transaction under the organization write lock (`lock_scope_ownership`). Recheck that the invitation code is unexpired, unrevoked, and unused, and that the organization configuration is consistent.
3. In one atomic operation, write to `pc_organization_accounts`, `pc_auth_passwords`, and, if needed, `pc_organizations`, activate membership, allocate the personal Scope and initial Access bindings, mark the invitation code as consumed, and write to `pc_auth_sessions`.
4. After commit, return `OrganizationSession` and issue the session cookie.

Invitation codes are **single-use**. The Server no longer replays registration receipts based on `consumed_invitation + token_digest`. If the response is lost, the user signs in with the email address and password just submitted. Resubmitting a consumed invitation code returns `409` without duplicating an account or personal Scope or overwriting an existing password.

### Password changes and recovery without SMTP

- **Self-service password change (`PUT /v1/auth/password`).** Verify the current password and compute the new Argon2id hash outside the lock. Within the transaction, update `pc_auth_passwords` using optimistic locking on `password_version`, increment `accounts.session_epoch` to revoke all other sessions, invalidate unused recovery links, and issue a new session for the current device. If `revoke_tokens=true`, also increment `accounts.token_epoch`.
- **Password reset without SMTP.** In the first version, only deployment administrators can issue a single-use recovery link valid for 30 minutes for a local account through the local CLI or an explicitly authorized operations endpoint. Organization administrators lack this privilege by default because issuing a reset link gives the issuer the ability to take over an account. Links must never be issued for external IdP accounts. Reissuing a link immediately invalidates previous unused links for the account. When the user submits `POST /v1/auth/password/reset`, the transaction verifies that the recovery code matches the current `password_version`, consumes the code, updates the password, and **increments both `session_epoch` and `token_epoch`** to invalidate all browser sessions and PATs immediately.

### Removing a member from an organization

Removing a member revokes their grants on managed Scopes and retains the `pc_organization_accounts` record. In the current single-organization mode, the removal transaction also increments the account's `token_epoch` to revoke all its local PATs. The account can still sign in with a password to check its status or accept a later invitation.

## Authentication middleware dispatch order

`server/middleware.py` dispatches strictly by credential carrier and reserved prefix, with no implicit downgrade or fallback between carriers.

```text
HTTP Request
  -> Check transport security & body limits
  -> Check organization storage access-required guard
  -> Public allowlist (/health, static, /dashboard/join, /v1/org-registration,
                       /v1/auth/login, /v1/auth/password/reset, /dashboard/session)
  -> Dedicated remote-skill auth branch
  -> Reject duplicate/malformed Authorization headers
  -> Has Authorization: Bearer <secret>?
       +-- prefix "pc_pat_"  -> PAT authenticator ONLY (failure -> 401, never fallback)
       +-- prefix "pc_sess_" -> Reject 401 (session secret cannot be used as Bearer)
       +-- other Bearer      -> Configured provider (Static / MultiBearer / External / legacy transition)
                                (failure -> 401, never fallback to Cookie)
  -> No Authorization header & browser/first-party session route?
       +-- Session cookie -> Session authenticator (PAT in cookie -> 401)
                             (mutations require Origin + CSRF token)
  -> Bind AuthenticationResult + CredentialContext (reset in finally)
```

The Server rejects static deployment tokens with the reserved prefixes `pc_pat_` and `pc_sess_` at configuration load time. The `MultiBearer` configuration stores only SHA-256 digests, so the original token prefixes are unavailable at load time. The middleware routes `pc_pat_` exclusively to the PAT authenticator and rejects `pc_sess_` as a bearer credential. When called directly, the `MultiBearer` provider rejects both prefixes before matching digests. If the authentication backend or database is unavailable, the Server returns `503` and never falls back to anonymous access.

## HTTP API

The paths below are relative to `/v1`. They follow PowerContext conventions for lowercase, underscore-separated JSON fields, UTC RFC 3339 timestamps, and a common error structure. All endpoints that return or accept passwords, recovery codes, or plaintext tokens require HTTPS (except on local loopback) and `Cache-Control: no-store`. Validation errors must never echo raw sensitive input in error details.

### New authentication and personal credential endpoints

| Method and path | JSON request body | Success response | Authentication requirements and behavior |
| --- | --- | --- | --- |
| `POST /auth/login` | `{email, password}` | `200 AuthSession` + `Set-Cookie` | Public, with login CSRF protection and rate limiting. Verifies the email address and password and creates an interactive session. |
| `GET /auth/session` | — | `200 AuthSession` | Interactive session. Returns current account and session metadata, distinct from the organization context in `/my/org-session`. |
| `POST /auth/logout` | — | `204` | Interactive session + CSRF. Revokes the current session on the Server and clears the cookie. |
| `POST /auth/reauthenticate` | `{password}` | `204` | Interactive session + CSRF. Refreshes the reauthentication window by updating `authenticated_at` for the current session. |
| `PUT /auth/password` | `{current_password, new_password, revoke_tokens?}` | `204` + `Set-Cookie` | Interactive session + CSRF. Changes the password, revokes other sessions, replaces the current session, and optionally revokes all PATs. |
| `POST /auth/password/reset` | `{code, new_password}` | `204` | Recovery code authorization. Consumes the single-use recovery code, updates the password, and revokes all sessions and PATs. |
| `GET /my/sessions` | — | `200 Session[]` | Interactive session. Lists metadata for the current account's active browser sessions. |
| `DELETE /my/sessions/{session_id}` | — | `204` | Interactive session + CSRF. Revokes the specified session. |
| `POST /my/sessions/revoke-others` | — | `204` | Interactive session + recent reauthentication + CSRF. Revokes all sessions except the current one. |
| `GET /my/tokens` | — | `200 Token[]` | Interactive session. Lists the current account's PAT metadata, excluding plaintext tokens and digests. |
| `POST /my/tokens` | `{name, description?, permission_profile, resource_mode, scope_ids?, expires_in_days?, idempotency_key?}` | `201 CreatedToken` | Interactive session + recent reauthentication + CSRF. Only the initial creation returns the plaintext token. Idempotent retries return metadata only. |
| `DELETE /my/tokens/{token_id}` | — | `204` | Interactive session + CSRF. Revokes only the specified PAT. |
| `POST /my/tokens/revoke-all` | — | `204` | Interactive session + recent reauthentication + CSRF. Revokes all PATs for the current account. |
| `POST /admin/accounts/{account_id}/password-reset` | `{}` | `201 PasswordResetIssueResponse` | Deployment-level recovery permission. Issues a single-use recovery link valid for 30 minutes. Also available through the local operations CLI. |

### Changes to existing endpoints and the Dashboard entry point

| Endpoint | Change |
| --- | --- |
| `POST /org-registration` | The request body changes from `{invitation_code, token_digest, name?}` to `{invitation_code, password, name?}`. Success returns `200 OrganizationSession` and sets the session cookie. |
| `PUT /my/account-token` | Deprecate and remove after the transition period. The replacements are `PUT /auth/password` and `/my/tokens`. |
| `POST /org-bootstrap`, `/orgs/{slug}/*`, `/my/orgs`, `/my/org-session`, `/my/org-membership-requests/*`, `/access/me` | Unchanged. |
| `POST /dashboard/session` | The form fields change from `token, next` to `email, password, csrf, next` and use the common sign-in service. An explicit sign-out action replaces submitting an empty token. Standalone static token mode retains a separate secondary entry point. |

### Response structures and error codes

| Structure | JSON fields |
| --- | --- |
| `AuthSession` | `account: {id, email, name}, session: {id, created_at, idle_expires_at, absolute_expires_at}, csrf_token?` |
| `Session` | `session_id, current, created_at, last_seen_at, idle_expires_at, absolute_expires_at` |
| `Token` | `token_id, selector, name, description, permission_profile, resource_mode, scope_ids, created_at, expires_at, last_used_at, revoked_at` |
| `CreatedToken` | All `Token` fields and an optional `token` string. The initial creation response must include `token`. Idempotent retries omit it. |
| `PasswordResetIssueResponse` | `recovery_id, code, expires_at` |

Error status codes follow existing conventions. `400` indicates invalid parameters or a password policy violation. `401` indicates missing authentication or invalid, expired, or revoked credentials. `403` indicates insufficient permissions, a PAT exceeding its capabilities or scope, failed CSRF validation, or an invalid invitation or recovery code. `404` means the target is missing or invisible to the caller. `409` indicates an account conflict, an already consumed invitation code, reuse of an idempotency key with different creation parameters, or a version conflict due to concurrent updates. `429` means an authentication rate limit has been reached. `503` means the authentication backend or storage is unavailable.

## Schema changes and migration strategy

The organization model uses seven tables, `pc_organizations`, `pc_organization_accounts`, `pc_organization_members`, `pc_invitation_codes`, `pc_teams`, `pc_projects`, and `pc_organization_scope_owners`. This proposal makes the following incremental changes to that schema.

- Keep the schemas of `pc_organizations`, `pc_organization_members`, `pc_invitation_codes`, `pc_teams`, `pc_projects`, `pc_organization_scope_owners`, and all `pc_access_*` tables unchanged.
- Modify `pc_organization_accounts` and add six authentication tables.

| Table | Change | Columns (`?` means nullable) | Keys, indexes, and constraints |
| --- | --- | --- | --- |
| `pc_organization_accounts` | Modify | `account_id, invited_email, name, token_digest?, state, auth_mode, session_epoch, token_epoch, email_verified_at?, created_at, updated_at` | Keep the primary key `account_id` and unique `invited_email`. Make `token_digest` nullable and remove it after the transition. Restrict `state` to `active / disabled` and `auth_mode` to `password / legacy_token_pending_enrollment`. Both `session_epoch` and `token_epoch` default to `1`. |
| `pc_auth_passwords` | Add | `account_id, password_verifier, password_version, created_at, updated_at` | Primary key `account_id` and foreign key referencing `pc_organization_accounts(account_id)`. Store the Argon2id PHC string and version separately in a 1:0..1 relationship. |
| `pc_auth_sessions` | Add | `session_id, secret_digest, account_id, session_epoch, created_at, authenticated_at, last_seen_at, idle_expires_at, absolute_expires_at, revoked_at?` | Primary key `session_id`. Unique `secret_digest` (SHA-256, 64 hexadecimal digits). Foreign key `account_id -> pc_organization_accounts(account_id)`. Indexes on `(account_id, revoked_at, created_at)`, `(absolute_expires_at)`, and `(idle_expires_at)`. |
| `pc_auth_tokens` | Add | `token_id, account_id, selector, secret_digest, token_kind, name, description?, permission_profile, resource_mode, token_epoch, created_at, expires_at?, last_used_at?, revoked_at?, revoked_by?, idempotency_digest?, request_digest?` | Primary key `token_id`. Both `selector` and `secret_digest` are individually unique. Unique constraint on `(account_id, idempotency_digest)`. Foreign key `account_id -> pc_organization_accounts(account_id)`. Index on `(account_id, revoked_at, created_at)`. Restrict `token_kind` to `pat / legacy_account_bearer`, `permission_profile` to `read / contribute / review / workspace`, and `resource_mode` to `selected / all_authorized`. |
| `pc_auth_token_scopes` | Add | `token_id, scope_id` | Composite primary key `(token_id, scope_id)`. Foreign key `token_id -> pc_auth_tokens(token_id)`. No cascading delete on `scope_id`, so deleting a Scope cannot silently reduce a restricted PAT's Scope set to an empty set. |
| `pc_auth_recovery_codes` | Add | `recovery_id, account_id, secret_digest, purpose, issued_by_type, issued_by_id, password_version, created_at, expires_at, used_at?, revoked_at?` | Primary key `recovery_id`. Unique `secret_digest`. Foreign key `account_id -> pc_organization_accounts(account_id)`. Index on `(account_id, used_at, revoked_at)`. Restrict `purpose` to `password_reset / legacy_password_enroll`. |
| `pc_auth_rate_limits` | Add | `bucket_key, window_started_at, attempt_count, blocked_until?, updated_at` | Primary key `bucket_key` (64-character keyed digest). Shares brute-force protection for sign-in and recovery across replicas. |

### Cross-database constraints and migration of existing accounts

All identifier and digest columns retain the exact binary comparison semantics of `identity_string(...)` for SQLite and OceanBase (MySQL compatibility mode), without relying on SQLite-specific partial unique indexes. All new authentication tables are excluded from portable archives and default data exports.

The migration handles two cases.

1. **The organization tables are still part of the unfrozen `000` draft.** Update the schema in the same `000` draft. Update the schema JSON for both databases, `manifest.json`, and `release/upgrade-support.json` together.
2. **The organization tables have already shipped in a frozen release.** Add a new incremental migration revision. Never modify frozen migration history. On upgrade, migrate existing `pc_organization_accounts.token_digest` values losslessly into `pc_auth_tokens(token_kind='legacy_account_bearer')` and mark the corresponding accounts with `auth_mode='legacy_token_pending_enrollment'`. Preserve the existing `account_id`, membership, Scope ownership, and all Access grants. Stop issuing new legacy account bearer tokens after the upgrade. Operators use `legacy_password_enroll` recovery links (or an explicitly enabled, time-limited enrollment entry point) to help existing account holders set passwords and switch to named PATs. Invalidate the old credentials once enrollment is complete. Never use an old SHA-256 digest as a password hash.

## Consistency across replicas and acceptance criteria

Acceptance testing uses two identically configured Server instances sharing a database.

- After sign-in or PAT creation on replica A, replica B immediately accepts the credential. After sign-out, revocation of a single PAT, a password change, or a password reset on replica B, replica A rejects the old credentials on the very next request.
- Concurrent failed sign-in attempts share rate-limit counters across replicas. Argon2id computation does not block the organization write lock.
- If replica B changes or resets the password after replica A verifies the old password but before A locks the account, A returns `401 invalid_credentials` without issuing a session or refreshing the reauthentication timestamp.
- Concurrent PAT creation on both replicas with the same account, key, and parameters returns the same `token_id` in both responses. Only one response includes `token`. Different parameters with the same key return `409 idempotency_conflict`.
- Configuration loading rejects static deployment tokens with reserved prefixes. `MultiBearer` rejects tokens with these prefixes even when their digests match.
- With two browser sessions and three PATs active concurrently for the same account, all resolve to the same `PrincipalRef`. Revoking one PAT leaves the other PATs and browser sessions unaffected.
- A PAT restricted to project A cannot read, write, search, discover, or count resources in project B. A PAT owned by an administrator cannot change passwords, create PATs, manage organization members, or grant access. Neither the internal MCP bridge nor deferred tasks can bypass these restrictions.
- After PAT revocation, new task submissions using that token return `401`. Queued tasks remain eligible to run within their original resource scope. If the original requester loses the required permission before execution, the worker refuses to run the task.
- Logs, validation error bodies, and portable archives must never contain plaintext passwords, session cookies, PATs, invitation codes, or recovery codes.

# Drawbacks

- **Password hashing requires explicit CPU and memory budgets.** Argon2id costs considerably more than verifying a SHA-256 digest alone. Sign-in and registration need a dedicated concurrency semaphore, thread pool, and shared rate-limit table to prevent memory pressure during concurrent sign-ins.
- **Server-side sessions and rate limiting increase write amplification and require cleanup.** Compared with stateless verification, the Server must also coalesce updates and clean up expired rows in `pc_auth_sessions` and `pc_auth_rate_limits`.
- **PAT resource restrictions affect many operations.** A route-level allowlist alone leaves room for bypasses in cross-Scope searches, aggregate counts, pagination cursors, the internal MCP bridge, and deferred tasks. Enforcement must systematically cover every supported operation.
- **Previously issued legacy account bearer tokens require a transition period.** This temporarily adds maintenance costs for configuration options, migration tests, and user upgrade instructions.

# Rationale and alternatives

- **Why choose opaque server-side sessions over JWTs?** PowerContext Server already connects directly to a shared relational database. Member removal, password changes, password resets, and single-device sign-out must take effect immediately on all replicas. Immediate JWT revocation would still require a denylist or state checks and would complicate key rotation and management of the exposure window after a token leak. Opaque sessions can reuse shared database transactions for strongly consistent revocation.
- **Why use Argon2id from `cryptography` over `hashlib.scrypt` or a new package?** The Server dependency graph already includes `cryptography>=46,<51`, avoiding a new native build dependency. Memory limits for `hashlib.scrypt` vary across OpenSSL distributions. Argon2id offers clearer semantics for PHC encoding and parameter upgrades.
- **Why resolve a PAT to the original user's `PrincipalRef` and apply credential restrictions instead of creating a separate `service` principal or Casbin role for each PAT?** Separate principals would duplicate all project grants and risk synchronization gaps when members are removed or project permissions change. Keeping the user principal and taking the intersection `User Grants & Org Eligibility & PAT Restrictions` directly reuses the existing authorization and audit boundaries.
- **Why replace recovery by retrying a consumed invitation code with single use followed by password sign-in?** Salted Argon2id cannot be recomputed for comparison in the same way as an unsalted digest. More importantly, a consumed invitation link should never become a permanent secondary authentication entry point. Once registration commits, signing in with the newly set credentials is simpler and reduces the attack surface.
- **Why reserve password resets without SMTP for deployment administrators by default instead of organization administrators?** Anyone who can obtain a reset link can take over the target account. This power belongs to sensitive identity operations and falls outside routine organization roster management. The first version limits it to deployment administrators so organization administrators gain no implicit way to cross Scope boundaries and read memory in another member's personal Scope.

# Prior art

- [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857) defines the model for organizations, teams, projects, members, and managed Scope ownership on which this proposal depends. It explicitly leaves account passwords, recovery after complete credential loss, and the experience for clients outside the Dashboard to future work.
- [RFC 1345](1345_scope_organization_and_agent_integration.md) defines Scope discovery and selection precedence. This proposal follows it for PAT resource restrictions and selection behavior when there is no default personal Scope.
- The main references for this design are GitHub's fine-grained personal access token model (identifying prefix, one-time plaintext display, fixed permission sets, selected resource boundaries, and independent expiration and revocation) and OWASP's recommendations for Argon2id and opaque server-side sessions.

# Unresolved questions

- **Optional switch for organization administrators to reset local members' passwords.** Should a later version offer an explicit deployment setting that allows organization administrators to issue password reset links for ordinary local members once the deployment explicitly accepts the trust implications of account takeover?
- **Compatibility window for legacy account bearer tokens.** How long should legacy tokens remain valid, how should users be prompted to migrate, and how should legacy tokens be disabled after the migration deadline? The release notes must specify these rules.
- **Granularity of PAT revocation in a multi-organization model.** Removing a member in the current single-organization mode revokes all local PATs for the account. Once an account can join multiple organizations, PATs will need to be bound to a specific organization, or revocation will need to affect only the relevant organization's grants while leaving other organizations unaffected.

# Future possibilities

- **Optional email verification and self-service password recovery over SMTP.** Reuse `email_verified_at` and `pc_auth_recovery_codes` to support self-service password resets and email ownership verification in deployments with an email service.
- **Browser-assisted device authorization for Desktop (Device Authorization Flow).** Let Desktop open the browser for user sign-in and authorization confirmation, then automatically issue a device-specific PAT and store it in the native system keychain without manual copying and pasting.
- **Multi-factor authentication (MFA / passkeys) and external identity federation (OIDC / SAML).** Add a `pc_auth_external_identities(issuer, subject, account_id)` mapping table alongside `pc_organization_accounts` to support enterprise SSO and a second authentication factor while preserving existing `account_id` values and Access grants.
- **Dedicated machine service accounts (Service Accounts).** Provide organization-level service accounts with dedicated credentials for CI/CD pipelines whose lifecycle is independent of any individual member's departure.
