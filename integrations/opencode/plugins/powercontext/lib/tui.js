/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
import { createElement, insert, setProp } from "@opentui/solid";
import { createSignal, onCleanup } from "solid-js";
import { lstatSync, readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { createHash } from "node:crypto";
import { execFile } from "node:child_process";
import { promisify } from "node:util";

//#region src/errors.ts
const REQUEST_ID_HEADER = "X-PowerContext-Request-ID";
const MAX_RESPONSE_BYTES = 1048576;
const PLUGIN_NAME = "powercontext-opencode";
const PLUGIN_VERSION = "0.0.1";
const PLUGIN_USER_AGENT = `${PLUGIN_NAME}/${PLUGIN_VERSION}`;
var ClientError = class extends Error {
	requestId;
	constructor(message, requestId) {
		super(message);
		this.name = new.target.name;
		this.requestId = requestId;
	}
};
var UnavailableError = class extends ClientError {
	path;
	constructor(path, cause) {
		super(`request to ${path} failed`);
		this.path = path;
		this.cause = cause;
	}
};
var RequestTimeoutError = class extends UnavailableError {};
var InvalidResponseError = class extends ClientError {
	path;
	constructor(path, requestId) {
		super(`response from ${path} violated the API schema`, requestId);
		this.path = path;
	}
};
var UnknownOperationError = class extends ClientError {
	operationId;
	constructor(operationId) {
		super(`unknown PowerContext operation: ${operationId}`);
		this.operationId = operationId;
	}
};
var ServerResponseError = class extends ClientError {
	statusCode;
	code;
	serverMessage;
	constructor(options) {
		super(`PowerContext returned HTTP ${options.statusCode}${options.code ? ` (${options.code})` : ""}`, options.requestId);
		this.statusCode = options.statusCode;
		this.code = options.code;
		this.serverMessage = options.message;
	}
};

//#endregion
//#region src/operations.generated.ts
const OPERATIONS = {
	bootstrap_organization: {
		method: "POST",
		path: "/v1/org-bootstrap",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	register_organization_account: {
		method: "POST",
		path: "/v1/org-registration",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	login_account: {
		method: "POST",
		path: "/v1/auth/login",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_auth_session: {
		method: "GET",
		path: "/v1/auth/session",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	logout_account: {
		method: "POST",
		path: "/v1/auth/logout",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	reauthenticate_account: {
		method: "POST",
		path: "/v1/auth/reauthenticate",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	change_account_password: {
		method: "PUT",
		path: "/v1/auth/password",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	reset_account_password: {
		method: "POST",
		path: "/v1/auth/password/reset",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	list_my_sessions: {
		method: "GET",
		path: "/v1/my/sessions",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	revoke_my_session: {
		method: "DELETE",
		path: "/v1/my/sessions/{session_id}",
		location: null,
		scopeMode: "none",
		pathParameters: ["session_id"],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	revoke_other_sessions: {
		method: "POST",
		path: "/v1/my/sessions/revoke-others",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	list_my_tokens: {
		method: "GET",
		path: "/v1/my/tokens",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_my_token: {
		method: "POST",
		path: "/v1/my/tokens",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [201],
		emptyStatuses: []
	},
	revoke_my_token: {
		method: "DELETE",
		path: "/v1/my/tokens/{token_id}",
		location: null,
		scopeMode: "none",
		pathParameters: ["token_id"],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	revoke_all_tokens: {
		method: "POST",
		path: "/v1/my/tokens/revoke-all",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-CSRF-Token", "Origin"],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	issue_password_reset: {
		method: "POST",
		path: "/v1/admin/accounts/{account_id}/password-reset",
		location: "body",
		scopeMode: "none",
		pathParameters: ["account_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	get_organization: {
		method: "GET",
		path: "/v1/orgs/{slug}",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	edit_organization: {
		method: "POST",
		path: "/v1/orgs/{slug}/edit",
		location: "body",
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	list_organization_members: {
		method: "GET",
		path: "/v1/orgs/{slug}/members",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_organization_member_kinds: {
		method: "GET",
		path: "/v1/orgs/{slug}/member-kinds",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	invite_organization_member: {
		method: "POST",
		path: "/v1/orgs/{slug}/members/invite",
		location: "body",
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	edit_organization_member: {
		method: "POST",
		path: "/v1/orgs/{slug}/members/{member_id}/edit",
		location: "body",
		scopeMode: "none",
		pathParameters: ["slug", "member_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	remove_organization_member: {
		method: "DELETE",
		path: "/v1/orgs/{slug}/members/{member_id}",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug", "member_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	list_my_organizations: {
		method: "GET",
		path: "/v1/my/orgs",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_my_organization_session: {
		method: "GET",
		path: "/v1/my/org-session",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_my_organization_requests: {
		method: "GET",
		path: "/v1/my/org-membership-requests",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	accept_organization_request: {
		method: "POST",
		path: "/v1/my/org-membership-requests/{slug}/accept",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	reject_organization_request: {
		method: "POST",
		path: "/v1/my/org-membership-requests/{slug}/reject",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	list_organization_teams: {
		method: "GET",
		path: "/v1/orgs/{slug}/teams",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_organization_team: {
		method: "POST",
		path: "/v1/orgs/{slug}/teams",
		location: "body",
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	assign_organization_team: {
		method: "PUT",
		path: "/v1/orgs/{slug}/members/{member_id}/team",
		location: "body",
		scopeMode: "none",
		pathParameters: ["slug", "member_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	list_organization_projects: {
		method: "GET",
		path: "/v1/orgs/{slug}/projects",
		location: null,
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_organization_project: {
		method: "POST",
		path: "/v1/orgs/{slug}/projects",
		location: "body",
		scopeMode: "none",
		pathParameters: ["slug"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	get_recall_manifest: {
		method: "POST",
		path: "/v1/recall/manifest",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_atomic_memories: {
		method: "POST",
		path: "/v1/atomic-memory/list",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	search_atomic_memory: {
		method: "POST",
		path: "/v1/atomic-memory/search",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	merge_atomic_memories: {
		method: "POST",
		path: "/v1/atomic-memory/merges",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	change_atomic_memory_lifecycle: {
		method: "POST",
		path: "/v1/atomic-memory/lifecycle",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	preview_atomic_memory_restoration: {
		method: "POST",
		path: "/v1/atomic-memory/restoration-previews",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	restore_atomic_memory: {
		method: "POST",
		path: "/v1/atomic-memory/restorations",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_atomic_memory_state: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/state",
		location: null,
		scopeMode: "current",
		pathParameters: ["scope_id", "artifact_id"],
		queryParams: [],
		headerParams: ["If-None-Match"],
		successStatuses: [200, 304],
		emptyStatuses: [304]
	},
	create_subject_source: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/subject-sources",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	get_profile_policy: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/profile-policy",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	put_profile_policy: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}/profile-policy",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	flush_profile: {
		method: "POST",
		path: "/v1/profile/flush",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_liveness: {
		method: "GET",
		path: "/health/live",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_readiness: {
		method: "GET",
		path: "/health/ready",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_server_info: {
		method: "GET",
		path: "/v1/server-info",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_capabilities: {
		method: "GET",
		path: "/v1/capabilities",
		location: "query",
		scopeMode: "none",
		pathParameters: [],
		queryParams: ["include_vector_backfill"],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_source_limits: {
		method: "GET",
		path: "/v1/source-limits",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_scopes: {
		method: "GET",
		path: "/v1/scopes",
		location: "query",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [
			"query",
			"query_field",
			"parent_scope_id",
			"external_reference_kind",
			"binding_integration",
			"binding_kind",
			"limit",
			"cursor"
		],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_scope: {
		method: "POST",
		path: "/v1/scopes",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	publish_artifact: {
		method: "POST",
		path: "/v1/artifact-publications",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	get_scope: {
		method: "GET",
		path: "/v1/scopes/{scope_id}",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	update_scope: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_default_scope: {
		method: "GET",
		path: "/v1/scopes/default",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	set_default_scope: {
		method: "PUT",
		path: "/v1/scopes/default",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	resolve_scope_selection: {
		method: "POST",
		path: "/v1/scopes/selection/resolve",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	resolve_scope_binding: {
		method: "POST",
		path: "/v1/scope-bindings/resolve",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	set_scope_binding: {
		method: "PUT",
		path: "/v1/scope-bindings",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	clear_scope_binding: {
		method: "POST",
		path: "/v1/scope-bindings/clear",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	capture_content_source: {
		method: "POST",
		path: "/v1/sources/content",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [202],
		emptyStatuses: []
	},
	capture_content_sources: {
		method: "POST",
		path: "/v1/sources/content/batch",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [202],
		emptyStatuses: []
	},
	capture_working_note: {
		method: "POST",
		path: "/v1/sources/working-notes",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [202],
		emptyStatuses: []
	},
	register_source_definition: {
		method: "POST",
		path: "/v1/source-definitions/register",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_connector_checkpoint: {
		method: "POST",
		path: "/v1/connector-checkpoints/get",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	submit_source_observation: {
		method: "POST",
		path: "/v1/source-observations",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [202],
		emptyStatuses: []
	},
	commit_connector_checkpoint: {
		method: "POST",
		path: "/v1/connector-checkpoints/commit",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	query_code: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/code/query",
		location: "body",
		scopeMode: "current",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	prepare_context: {
		method: "POST",
		path: "/v1/context/prepare",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	check_context: {
		method: "POST",
		path: "/v1/context/check",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: ["X-PowerContext-Resolve-Target"],
		successStatuses: [200],
		emptyStatuses: []
	},
	prepare_bootstrap_context: {
		method: "POST",
		path: "/v1/context/bootstrap",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	record_bootstrap_delivery: {
		method: "POST",
		path: "/v1/context/bootstrap/receipts",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_work_contract: {
		method: "POST",
		path: "/v1/work/contracts/create",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [202],
		emptyStatuses: []
	},
	handoff_current_work: {
		method: "POST",
		path: "/v1/work/handoffs/prepare-current",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	acknowledge_handoff: {
		method: "POST",
		path: "/v1/work/handoffs/acknowledge",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	record_task_outcome: {
		method: "POST",
		path: "/v1/work/outcomes/record",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [202],
		emptyStatuses: []
	},
	activate_handoff: {
		method: "POST",
		path: "/v1/handoff/activate",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	prepare_handoff: {
		method: "POST",
		path: "/v1/handoff/prepare",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	finalize_handoff: {
		method: "POST",
		path: "/v1/handoff/finalize",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	commit_handoff: {
		method: "POST",
		path: "/v1/handoff/commit",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	continue_handoff: {
		method: "POST",
		path: "/v1/handoff/continue",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	prepare_handoff_hint: {
		method: "POST",
		path: "/v1/handoff/hint",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	flush_topic_memory: {
		method: "POST",
		path: "/v1/topic-memory/flush",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_plugins: {
		method: "GET",
		path: "/v1/plugins",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_plugin: {
		method: "GET",
		path: "/v1/plugins/{name}",
		location: null,
		scopeMode: "none",
		pathParameters: ["name"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_plugin_openapi: {
		method: "GET",
		path: "/v1/plugins/{name}/openapi.json",
		location: null,
		scopeMode: "none",
		pathParameters: ["name"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	pc_source_runners: {
		method: "GET",
		path: "/v1/source-runners",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	register_source_runner: {
		method: "POST",
		path: "/v1/source-runners",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201, 200],
		emptyStatuses: []
	},
	sync_source_runner: {
		method: "POST",
		path: "/v1/source-runners/{runner}/sync",
		location: "body",
		scopeMode: "none",
		pathParameters: ["runner"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	update_source_runner: {
		method: "PATCH",
		path: "/v1/source-runners/{runner}",
		location: "body",
		scopeMode: "none",
		pathParameters: ["runner"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	delete_source_runner: {
		method: "DELETE",
		path: "/v1/source-runners/{runner}",
		location: null,
		scopeMode: "none",
		pathParameters: ["runner"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	pc_source_status: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/source-targets",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	pc_source_add: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/source-targets",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201, 200],
		emptyStatuses: []
	},
	pc_source_target_set_enabled: {
		method: "PATCH",
		path: "/v1/scopes/{scope_id}/source-targets/{target_id}",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id", "target_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	pc_source_target_delete: {
		method: "DELETE",
		path: "/v1/scopes/{scope_id}/source-targets/{target_id}",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id", "target_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [204],
		emptyStatuses: [204]
	},
	pc_source_target_transfer: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/source-targets/{target_id}/transfer",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id", "target_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_plugin_scopes: {
		method: "GET",
		path: "/v1/plugins/{name}/scopes",
		location: "query",
		scopeMode: "none",
		pathParameters: ["name"],
		queryParams: ["cursor", "limit"],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	merge_artifacts: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/merges",
		location: "body",
		scopeMode: "current",
		pathParameters: ["scope_id", "family"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_artifact_governance: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/governance",
		location: null,
		scopeMode: "current",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	forget_artifact: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/forget",
		location: "body",
		scopeMode: "current",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	restore_artifact: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/restorations",
		location: "body",
		scopeMode: "current",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	search_artifacts: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/search",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id", "family"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_topic_memory_processing_status: {
		method: "POST",
		path: "/v1/topic-memory/processing/status",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_topic_memory_processing_block: {
		method: "POST",
		path: "/v1/topic-memory/processing/blocks/get",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	retry_topic_memory_processing: {
		method: "POST",
		path: "/v1/topic-memory/processing/retry",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	search_topic_memory: {
		method: "POST",
		path: "/v1/topic-memory/search",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_topic_memory: {
		method: "POST",
		path: "/v1/topic-memory/get",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	flush_memory: {
		method: "POST",
		path: "/v1/memory/flush",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	remember_memory: {
		method: "POST",
		path: "/v1/memory/remember",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	search_memory: {
		method: "POST",
		path: "/v1/memory/search",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_memory_capacity: {
		method: "POST",
		path: "/v1/memory/capacity",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_memory_entries: {
		method: "POST",
		path: "/v1/memory/entries/list",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_memory_entry: {
		method: "POST",
		path: "/v1/memory/entries/get",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	revise_memory_entry: {
		method: "POST",
		path: "/v1/memory/entries/revise",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	retire_memory_entry: {
		method: "POST",
		path: "/v1/memory/entries/retire",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_memory_changes: {
		method: "POST",
		path: "/v1/memory/changes",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_artifact_processing_status: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/processing-status",
		location: "query",
		scopeMode: "current",
		pathParameters: ["scope_id"],
		queryParams: ["family"],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_dream_runs: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/dream",
		location: "query",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [
			"status",
			"operation",
			"cursor",
			"limit"
		],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_dream_run: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/dream",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [202, 200],
		emptyStatuses: []
	},
	get_dream_run: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/dream/{run_id}",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id", "run_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	propose_experience: {
		method: "POST",
		path: "/v1/experience/propose",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	generate_experience: {
		method: "POST",
		path: "/v1/experience/generate",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_experience: {
		method: "POST",
		path: "/v1/experience/get",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	propose_skill: {
		method: "POST",
		path: "/v1/skill/propose",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	generate_skill: {
		method: "POST",
		path: "/v1/skill/generate",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_skill: {
		method: "POST",
		path: "/v1/skill/get",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_managed_skills: {
		method: "POST",
		path: "/v1/skill/library",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	update_skill_lifecycle: {
		method: "POST",
		path: "/v1/skill/lifecycle",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_skill_package_manifest: {
		method: "POST",
		path: "/v1/skill/package/manifest",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	download_skill_package: {
		method: "POST",
		path: "/v1/skill/package/download",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	propose_skill_package: {
		method: "POST",
		path: "/v1/skill/package/propose",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	record_skill_usage: {
		method: "POST",
		path: "/v1/skill/usage",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	list_remote_skill_targets: {
		method: "POST",
		path: "/v1/skill/remote/targets",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_remote_skill_target: {
		method: "POST",
		path: "/v1/skill/remote/target/create",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	enroll_remote_skill_target: {
		method: "POST",
		path: "/v1/skill/remote/target/enroll",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	rename_remote_skill_target: {
		method: "POST",
		path: "/v1/skill/remote/target/rename",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	revoke_remote_skill_target: {
		method: "POST",
		path: "/v1/skill/remote/target/revoke",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	publish_remote_skill: {
		method: "POST",
		path: "/v1/skill/remote/publication/publish",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	unpublish_remote_skill: {
		method: "POST",
		path: "/v1/skill/remote/publication/unpublish",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	reconcile_remote_skills: {
		method: "POST",
		path: "/v1/skill/remote/reconcile",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	download_remote_skill_package: {
		method: "POST",
		path: "/v1/skill/remote/package/download",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	record_remote_skill_receipt: {
		method: "POST",
		path: "/v1/skill/remote/receipt",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	scan_external_skills: {
		method: "POST",
		path: "/v1/external-skills/scan",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_external_skills: {
		method: "POST",
		path: "/v1/external-skills/list",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	resolve_external_skill: {
		method: "POST",
		path: "/v1/external-skills/resolve",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	import_external_skill: {
		method: "POST",
		path: "/v1/external-skills/import",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_candidates: {
		method: "POST",
		path: "/v1/candidates/list",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_candidate: {
		method: "POST",
		path: "/v1/candidates/get",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	approve_candidate: {
		method: "POST",
		path: "/v1/candidates/approve",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	reject_candidate: {
		method: "POST",
		path: "/v1/candidates/reject",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	revise_candidate: {
		method: "POST",
		path: "/v1/candidates/revise",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_candidate_history: {
		method: "POST",
		path: "/v1/candidates/history",
		location: "body",
		scopeMode: "current",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_stats: {
		method: "POST",
		path: "/v1/stats",
		location: "body",
		scopeMode: "selection",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_handoff_report: {
		method: "POST",
		path: "/v1/handoff-reports/get",
		location: "body",
		scopeMode: "selection",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_sources: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/sources",
		location: "query",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: ["limit", "cursor"],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_source: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/sources",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	get_source: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/sources/{source_type}/{source_id}",
		location: null,
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"source_type",
			"source_id"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_artifact: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/artifacts",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	list_artifacts: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}",
		location: "query",
		scopeMode: "none",
		pathParameters: ["scope_id", "family"],
		queryParams: [
			"tag",
			"tag_match",
			"limit",
			"cursor"
		],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	resolve_artifact_handle: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifact-handles/{family}/{key}",
		location: null,
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"family",
			"key"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	bind_artifact_handle: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}/artifact-handles/{family}/{key}",
		location: "body",
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"family",
			"key"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_artifact: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}",
		location: null,
		scopeMode: "current",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: ["If-None-Match"],
		successStatuses: [200, 304],
		emptyStatuses: [304]
	},
	replace_artifact: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}",
		location: "body",
		scopeMode: "current",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: ["If-Match"],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_artifact_tags: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags",
		location: null,
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: ["If-None-Match"],
		successStatuses: [200, 304],
		emptyStatuses: [304]
	},
	replace_artifact_tags: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags",
		location: "body",
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: [],
		headerParams: ["If-Match"],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_memory_entry_tags: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/memory/{artifact_id}/entries/{entry_id}/tags",
		location: null,
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"artifact_id",
			"entry_id"
		],
		queryParams: [],
		headerParams: ["If-None-Match"],
		successStatuses: [200, 304],
		emptyStatuses: [304]
	},
	replace_memory_entry_tags: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}/artifacts/memory/{artifact_id}/entries/{entry_id}/tags",
		location: "body",
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"artifact_id",
			"entry_id"
		],
		queryParams: [],
		headerParams: ["If-Match"],
		successStatuses: [200],
		emptyStatuses: []
	},
	query_artifact_tags: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/artifact-tags/query",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_artifact_revision: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}",
		location: null,
		scopeMode: "current",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id",
			"revision"
		],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_artifact_rendering: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/rendering",
		location: "query",
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: ["revision"],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_artifact_revisions: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions",
		location: "query",
		scopeMode: "none",
		pathParameters: [
			"scope_id",
			"family",
			"artifact_id"
		],
		queryParams: ["limit", "cursor"],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_deployment_prompt_assignment: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/prompt-assignment",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	set_deployment_prompt_assignment: {
		method: "PUT",
		path: "/v1/scopes/{scope_id}/prompt-assignment",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_prompt_configuration: {
		method: "GET",
		path: "/v1/scopes/{scope_id}/prompts/{prompt_key}",
		location: null,
		scopeMode: "none",
		pathParameters: ["scope_id", "prompt_key"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	generate_prompt_demonstrations: {
		method: "POST",
		path: "/v1/scopes/{scope_id}/prompts/{prompt_key}/demonstrations",
		location: "body",
		scopeMode: "none",
		pathParameters: ["scope_id", "prompt_key"],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_connection_identity: {
		method: "GET",
		path: "/v1/connection/identity",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	get_access_principal: {
		method: "GET",
		path: "/v1/access/me",
		location: null,
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	check_access: {
		method: "POST",
		path: "/v1/access/check",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_access_resources: {
		method: "POST",
		path: "/v1/access/resources/list",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_access_roles: {
		method: "POST",
		path: "/v1/access/roles/list",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_access_bindings: {
		method: "POST",
		path: "/v1/access/bindings/list",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	create_access_binding: {
		method: "POST",
		path: "/v1/access/bindings/create",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [201],
		emptyStatuses: []
	},
	revoke_access_binding: {
		method: "POST",
		path: "/v1/access/bindings/revoke",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	replace_access_binding: {
		method: "POST",
		path: "/v1/access/bindings/replace",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	list_access_audit: {
		method: "POST",
		path: "/v1/access/audit/list",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	plan_access_ownership: {
		method: "POST",
		path: "/v1/access/ownership/plan",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	},
	apply_access_ownership: {
		method: "POST",
		path: "/v1/access/ownership/apply",
		location: "body",
		scopeMode: "none",
		pathParameters: [],
		queryParams: [],
		headerParams: [],
		successStatuses: [200],
		emptyStatuses: []
	}
};
const OPERATION_IDS = Object.keys(OPERATIONS);

//#endregion
//#region src/request-construction.ts
function queryString(payload) {
	const params = new URLSearchParams();
	for (const [key, value] of Object.entries(payload ?? {})) {
		if (value === void 0 || value === null) continue;
		for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item));
	}
	const encoded = params.toString();
	return encoded ? `?${encoded}` : "";
}
function encodePathSegment(value) {
	return encodeURIComponent(String(value)).replace(/[!'()*]/g, (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`);
}
function headerPayloadKey(name) {
	return name.toLowerCase().replaceAll("-", "_");
}
function prepareRequest(spec, payload) {
	const remaining = { ...payload ?? {} };
	let path = spec.path;
	for (const name of spec.pathParameters) {
		const value = remaining[name];
		if (value === void 0 || value === null) throw new TypeError(`${spec.method} ${spec.path} requires ${name}`);
		path = path.replace(`{${name}}`, encodePathSegment(value));
		delete remaining[name];
	}
	const headers = {};
	for (const name of spec.headerParams) {
		const alias = headerPayloadKey(name);
		const value = remaining[name] ?? remaining[alias];
		delete remaining[name];
		delete remaining[alias];
		if (value !== void 0 && value !== null) headers[name] = String(value);
	}
	const queryPayload = {};
	for (const name of spec.queryParams) {
		const value = remaining[name];
		delete remaining[name];
		if (value !== void 0 && value !== null) queryPayload[name] = value;
	}
	return {
		path,
		query: queryString(queryPayload),
		headers,
		body: spec.location === "body" ? remaining : void 0
	};
}
function hasStatus(statuses, status) {
	return statuses.includes(status);
}
function isRedirect(status) {
	return status >= 300 && status < 400;
}

//#endregion
//#region src/transport.ts
function optionalText(value) {
	return typeof value === "string" ? value.trim() || void 0 : void 0;
}
function optionalBoolean(value, name) {
	if (value === void 0) return void 0;
	if (typeof value !== "boolean") throw new Error(`${name} must be a boolean`);
	return value;
}
function environmentBoolean(env, name) {
	if (env[name] === void 0) return void 0;
	const value = env[name].trim().toLowerCase();
	if ([
		"true",
		"1",
		"yes",
		"on"
	].includes(value)) return true;
	if ([
		"false",
		"0",
		"no",
		"off"
	].includes(value)) return false;
	throw new Error(`${name} must be a boolean (true/false, 1/0, yes/no, on/off)`);
}
function readSavedClient(host, env) {
	const home = optionalText(env.HOME) ?? homedir();
	const configuredPath = optionalText(env.POWERCONTEXT_CLIENT_CONFIG_FILE);
	const path = configuredPath?.startsWith("~/") ? join(home, configuredPath.slice(2)) : configuredPath ?? join(home, ".config", "powercontext", "clients.json");
	let contents;
	try {
		contents = readFileSync(path, "utf8");
	} catch (error) {
		if (error.code === "ENOENT") return {};
		throw new Error("Unable to read PowerContext client configuration", { cause: error });
	}
	let document;
	try {
		document = JSON.parse(contents);
	} catch {
		throw new Error("PowerContext client configuration must be valid JSON");
	}
	if (!document || typeof document !== "object" || Array.isArray(document) || document.version !== 1) throw new Error("PowerContext client configuration must have version 1");
	const hosts = document.hosts;
	if (!hosts || typeof hosts !== "object" || Array.isArray(hosts)) throw new Error("PowerContext client configuration hosts must be an object");
	const value = hosts[host];
	if (value === void 0) return {};
	if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("PowerContext saved host configuration must be an object");
	const entry = value;
	if (entry.server_url !== void 0 && !optionalText(entry.server_url)) throw new Error("PowerContext saved server_url must be a non-empty string");
	return {
		server_url: optionalText(entry.server_url),
		allow_insecure_http: optionalBoolean(entry.allow_insecure_http, "allow_insecure_http")
	};
}
function normalizeServerUrl(value, allowInsecureHttp = false, name = "PowerContext server URL") {
	optionalBoolean(allowInsecureHttp, "allowInsecureHttp");
	let url;
	try {
		url = new URL(value);
	} catch {
		throw new Error(`${name} must be a valid HTTP(S) URL`);
	}
	if (!["http:", "https:"].includes(url.protocol)) throw new Error(`${name} must use HTTP or HTTPS`);
	if (url.username || url.password || url.search || url.hash) throw new Error(`${name} must not contain credentials, a query, or a fragment`);
	const host = url.hostname.toLowerCase().replace(/^\[/, "").replace(/\]$/, "");
	const octets = host.split(".");
	const loopback = host === "localhost" || host === "::1" || octets.length === 4 && octets[0] === "127" && octets.every((octet) => /^\d{1,3}$/.test(octet) && Number(octet) <= 255);
	if (url.protocol === "http:" && !loopback && !allowInsecureHttp) throw new Error(`${name} must use HTTPS outside loopback; explicitly enable allow_insecure_http to permit plaintext HTTP`);
	return url.toString().replace(/\/+$/, "").replace(/\/mcp$/, "").replace(/\/+$/, "");
}
function resolveTransport(host, env, nativeUrl, nativeConsent, defaultUrl) {
	const prefix = `POWERCONTEXT_${host.toUpperCase()}`;
	const saved = readSavedClient(host, env);
	const environmentUrl = optionalText(env[`${prefix}_BASE_URL`]) ?? optionalText(env[`${prefix}_SERVER_URL`]) ?? optionalText(env[`${prefix}_ENDPOINT`]) ?? optionalText(env.POWERCONTEXT_CLIENT_SERVER_URL);
	const pluginUrl = optionalText(nativeUrl);
	const selectedUrl = environmentUrl ?? pluginUrl ?? saved.server_url ?? defaultUrl;
	const normalized = selectedUrl === void 0 ? void 0 : normalizeServerUrl(selectedUrl, true, `${prefix}_BASE_URL`);
	const savedUrl = saved.server_url === void 0 ? void 0 : normalizeServerUrl(saved.server_url, true);
	const hostConsent = environmentBoolean(env, `${prefix}_ALLOW_INSECURE_HTTP`);
	const commonConsent = environmentBoolean(env, "POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP");
	const pluginConsent = optionalBoolean(nativeConsent, "allowInsecureHttp");
	const nativeEndpoint = pluginUrl === void 0 ? void 0 : normalizeServerUrl(pluginUrl, true);
	const allowInsecureHttp = hostConsent ?? commonConsent ?? (pluginConsent === false ? false : normalized !== void 0 && normalized === nativeEndpoint ? pluginConsent : void 0) ?? (normalized !== void 0 && normalized === savedUrl ? saved.allow_insecure_http : void 0) ?? false;
	return {
		baseUrl: normalized === void 0 ? void 0 : normalizeServerUrl(normalized, allowInsecureHttp, `${prefix}_BASE_URL`),
		allowInsecureHttp,
		source: environmentUrl ? "environment" : pluginUrl ? "plugin" : saved.server_url ? "saved" : "default"
	};
}
const CREDENTIAL_DIRECTORIES = {
	dsh: ["DSH_HOME", ".dsh"],
	opencode: ["OPENCODE_CONFIG_DIR", ".config/opencode"],
	pi: ["PI_CODING_AGENT_DIR", ".pi/agent"]
};
/**
* Return the Authorization header that `powercontext setup` saved for this host and Server, or undefined.
*
* As in powercontext.cli.authorization.read_stored_authorization, the record counts only when it is a regular file
* that no other user can access, has version 1, holds a complete Bearer header, and names the same Server as
* `baseUrl`, so the credential never reaches another endpoint. Any other record is ignored, not reported.
*/
function storedAuthorization(host, env, baseUrl) {
	const [variable, fallback] = CREDENTIAL_DIRECTORIES[host];
	const home = optionalText(env.HOME) ?? homedir();
	const configured = env[variable];
	const path = join(!configured?.trim() ? join(home, fallback) : configured === "~" ? home : configured.startsWith("~/") ? join(home, configured.slice(2)) : configured, "powercontext", "credentials.json");
	try {
		const file = lstatSync(path);
		if (!file.isFile() || process.platform !== "win32" && (file.mode & 63) !== 0) return void 0;
		const record$1 = JSON.parse(readFileSync(path, "utf8"));
		if (!record$1 || typeof record$1 !== "object" || Array.isArray(record$1)) return void 0;
		const { version, server_url: serverUrl, authorization } = record$1;
		if (version !== 1 || typeof serverUrl !== "string" || typeof authorization !== "string") return void 0;
		if (normalizeServerUrl(serverUrl, true) !== normalizeServerUrl(baseUrl, true)) return void 0;
		return /^Bearer [\x21-\x7e]+$/.test(authorization) ? authorization : void 0;
	} catch {
		return;
	}
}

//#endregion
//#region src/client.ts
function combineSignals(signals) {
	if (signals.length === 1) return signals[0];
	if (typeof AbortSignal.any === "function") return AbortSignal.any([...signals]);
	const controller = new AbortController();
	for (const signal of signals) if (signal.aborted) controller.abort(signal.reason);
	else signal.addEventListener("abort", () => controller.abort(signal.reason), { once: true });
	return controller.signal;
}
function createTimeoutSignal(timeoutMs) {
	if (typeof AbortSignal.timeout === "function") return AbortSignal.timeout(timeoutMs);
	const controller = new AbortController();
	setTimeout(() => controller.abort(), timeoutMs).unref();
	return controller.signal;
}
async function readLimitedBody(response) {
	const declared = response.headers.get("content-length");
	const parsedLength = declared === null ? void 0 : Number(declared);
	const declaredBytes = parsedLength !== void 0 && Number.isFinite(parsedLength) && parsedLength >= 0 ? parsedLength : void 0;
	if (declaredBytes !== void 0 && declaredBytes > MAX_RESPONSE_BYTES) {
		try {
			await response.body?.cancel();
		} catch {}
		throw new InvalidResponseError("/");
	}
	if (!response.body) return new Uint8Array();
	const reader = response.body.getReader();
	const chunks = [];
	let length = 0;
	try {
		while (true) {
			const { done, value } = await reader.read();
			if (done) break;
			if (!value?.byteLength) continue;
			if (length + value.byteLength > MAX_RESPONSE_BYTES) {
				try {
					await reader.cancel();
				} catch {}
				throw new InvalidResponseError("/");
			}
			chunks.push(value);
			length += value.byteLength;
			if (declaredBytes === void 0 && length === MAX_RESPONSE_BYTES) {
				try {
					await reader.cancel();
				} catch {}
				throw new InvalidResponseError("/");
			}
		}
	} finally {
		reader.releaseLock();
	}
	const body = new Uint8Array(length);
	let offset = 0;
	for (const chunk of chunks) {
		body.set(chunk, offset);
		offset += chunk.byteLength;
	}
	return body;
}
var PowerContextClient = class {
	fetchImpl;
	constructor(options) {
		this.options = options;
		this.options = {
			...options,
			baseUrl: normalizeServerUrl(options.baseUrl, options.allowInsecureHttp)
		};
		this.fetchImpl = options.fetch ?? fetch;
	}
	async request(id, payload, signal) {
		if (!(id in OPERATIONS)) throw new UnknownOperationError(id);
		const spec = OPERATIONS[id];
		const prepared = prepareRequest(spec, payload);
		const timeoutSignal = createTimeoutSignal(this.options.requestTimeoutMs);
		const requestSignal = signal ? combineSignals([timeoutSignal, signal]) : timeoutSignal;
		try {
			const response = await this.fetchImpl(this.url(prepared), this.init(spec, prepared, requestSignal));
			const success = response.status >= 200 && response.status < 300 || hasStatus(spec.successStatuses, response.status);
			if (isRedirect(response.status) && !success) throw new InvalidResponseError(spec.path);
			const bytes = await readLimitedBody(response);
			const requestId = response.headers.get(REQUEST_ID_HEADER) ?? void 0;
			if (!success) {
				let error = {};
				try {
					error = JSON.parse(Buffer.from(bytes).toString("utf8"));
				} catch {}
				throw new ServerResponseError({
					statusCode: response.status,
					requestId,
					code: error.error?.code,
					message: error.error?.message
				});
			}
			if (hasStatus(spec.emptyStatuses, response.status)) {
				if (bytes.byteLength !== 0) throw new InvalidResponseError(spec.path, requestId);
				return {
					kind: "json",
					value: null,
					status: response.status,
					requestId,
					etag: response.headers.get("ETag") ?? void 0
				};
			}
			try {
				return {
					kind: "json",
					value: JSON.parse(Buffer.from(bytes).toString("utf8")),
					status: response.status,
					requestId,
					etag: response.headers.get("ETag") ?? void 0
				};
			} catch {
				throw new InvalidResponseError(spec.path, requestId);
			}
		} catch (error) {
			if (error instanceof ServerResponseError || error instanceof InvalidResponseError || error instanceof UnknownOperationError) throw error;
			if (timeoutSignal.aborted && requestSignal.reason === timeoutSignal.reason) throw new RequestTimeoutError(prepared.path, error);
			throw new UnavailableError(prepared.path, error);
		}
	}
	url(request) {
		return `${this.options.baseUrl.replace(/\/+$/, "")}${request.path}${request.query}`;
	}
	init(spec, request, signal) {
		const headers = {
			"X-PowerContext-Dream-Contract": "2",
			Accept: "application/json",
			"User-Agent": PLUGIN_USER_AGENT,
			...request.headers
		};
		if (this.options.authorization) headers.Authorization = this.options.authorization;
		const init = {
			method: spec.method,
			headers,
			redirect: "manual",
			signal
		};
		if (spec.location === "body") {
			headers["Content-Type"] = "application/json";
			init.body = JSON.stringify(request.body ?? {});
		}
		return init;
	}
};

//#endregion
//#region src/memory-compatibility.ts
/** Build the host-specific recovery instruction for an incompatible Memory protocol. */
function memoryProtocolRecovery(setupCommand) {
	return `Update the PowerContext CLI/SDK and plugin to a release compatible with the Server; run powercontext setup ${setupCommand} for the affected profile, then fully restart the host and rerun Doctor. Search again for an Atomic Memory artifact reference before retrying. Do not drop collection CAS preconditions or automatically replay writes.`;
}
function record(value) {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}
function memoryProtocolCheck(contracts, projection, setupCommand) {
	const memory = record(contracts) ? contracts["memory.explicit"] : void 0;
	const version = record(memory) ? projection === "openapi" ? memory : memory.version : void 0;
	return record(version) && version.major === 1 && Number.isInteger(version.minor) && Number(version.minor) >= 0 ? {
		ok: true,
		code: "memory_protocol_compatible",
		message: "The Server declares Atomic Memory protocol v1. Write behavior was not tested."
	} : {
		ok: false,
		code: "memory_protocol_mismatch",
		message: "The Server does not declare the Atomic Memory protocol required by this plugin. Health checks alone do not establish compatibility.",
		recovery: memoryProtocolRecovery(setupCommand)
	};
}

//#endregion
//#region src/memory-operations.ts
var MemoryOperationError = class extends Error {
	code;
	constructor(code, message) {
		super(message);
		this.name = "MemoryOperationError";
		this.code = code;
	}
};
const DEFAULT_HINTS = {
	revision: "Use the content ETag returned by pc_memory_get for this exact current revision.",
	stateVersion: "Supply the current state_version from search, list or pc_memory_state."
};
function atomicReference(value) {
	if (!value || typeof value !== "object" || Array.isArray(value)) throw new MemoryOperationError("invalid_request", "Supply the exact Atomic Memory artifact reference.");
	const ref = value;
	if (ref.family !== "atomic-memory" || typeof ref.artifact_id !== "string" || !/^[\x21-\x7E]{1,128}$/.test(ref.artifact_id) || typeof ref.revision !== "number" || !Number.isSafeInteger(ref.revision) || ref.revision < 1) throw new MemoryOperationError("invalid_request", "Supply the exact Atomic Memory artifact reference.");
	return {
		family: "atomic-memory",
		artifact_id: ref.artifact_id,
		revision: ref.revision
	};
}
/** Translate maintained Memory operations at their identity and write boundary. */
async function requestMemoryOperation(client, operationId, payload, scopeId, signal, hints = DEFAULT_HINTS) {
	const body = payload ?? {};
	if (operationId === "list_memory_entries") return client.request("list_atomic_memories", {
		scope_id: scopeId,
		states: body.states ?? (body.include_inactive ? [
			"active",
			"forgotten",
			"merged",
			"retired"
		] : ["active"]),
		limit: body.limit ?? 50,
		cursor: body.cursor
	}, signal);
	if (![
		"get_memory_entry",
		"revise_memory_entry",
		"retire_memory_entry"
	].includes(operationId)) return void 0;
	const ref = atomicReference(body.artifact);
	const identity = {
		scope_id: scopeId,
		family: ref.family,
		artifact_id: ref.artifact_id
	};
	if (operationId === "get_memory_entry") {
		const head = await client.request("get_artifact", identity, signal);
		const current = head.value;
		if (head.kind === "json" && current?.revision === ref.revision) return head;
		return client.request("get_artifact_revision", {
			...identity,
			revision: ref.revision
		}, signal);
	}
	if (operationId === "revise_memory_entry") {
		if (typeof body.if_match !== "string" || body.if_match !== `"revision:${ref.revision}"`) throw new MemoryOperationError("invalid_request", hints.revision);
		return client.request("replace_artifact", {
			...identity,
			if_match: body.if_match,
			content: {
				kind: body.kind,
				text: body.text
			}
		}, signal);
	}
	if (typeof body.state_version !== "number" || !Number.isSafeInteger(body.state_version) || body.state_version < 0) throw new MemoryOperationError("invalid_request", hints.stateVersion);
	return client.request("change_atomic_memory_lifecycle", {
		scope_id: scopeId,
		target: {
			artifact: ref,
			state_version: body.state_version
		},
		state: "forgotten"
	}, signal);
}

//#endregion
//#region src/prompt-privacy.ts
const SECRET_PATTERNS = [
	/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/giu,
	/(?<![\w-])["']?(?:HTTP(?:_[A-Za-z0-9]+)*_|(?:[A-Za-z0-9]+-)*)(?:authorization|cookie)\b["'`*]*[ \t]*[:=]\**(?![ \t]*(?:true|false|yes|no|on|off|null|none|(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})|"(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})"|'(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})')[`")'\]}]*[,.;]?[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:$|\r?\n(?![ \t])))[ \t]*[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*/giu,
	/(?<![\w-])["']?(?!(?:bos|eos|pad|unk|sep|cls|mask)_token\b)[\w-]*?(?:api[_ -]?key|access[_ -]?(?:key(?:[_-]id)?|token)|client[_ -]?secret|secret(?:[_ -]?key)?|private[_ -]?key|password|passwd|passphrase|token|authorization|cookie)\b["'`*]*[\s \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[:=]\**(?![ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:\r?\n[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?(?:true|false|yes|no|on|off|null|none|(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})|"(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})"|'(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})')(?:[\s,;)\]}`'" \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]|\.(?![^\s \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff])|$))[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:\r?\n[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?(?:(?:bearer|basic)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?(?:"[^"\r\n]*"|'[^'\r\n]*'|`[^`\r\n]*`|[^\s,;}\] \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)/giu,
	/(?<![\w-])bearer[\s \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+[A-Za-z0-9._~+/=-]{8,}(?![\w-])/giu,
	/(?<![\w-])(?:sk-[A-Za-z0-9][A-Za-z0-9_-]{7,}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|xox[baprs]-[A-Za-z0-9-]{8,})(?![\w-])/giu
];
/** Return text with recognized credential-shaped values replaced. */
function scrubSecrets(text, authorization) {
	const credential = authorization?.replace(/^Bearer\s+/iu, "");
	if (credential) text = text.replaceAll(credential, "[REDACTED]");
	return SECRET_PATTERNS.reduce((scrubbed, pattern) => scrubbed.replace(pattern, "[REDACTED]"), text);
}
/** Detect secrets without rejecting ordinary words that merely contain a marker. */
function containsSecret(text, authorization) {
	return scrubSecrets(text, authorization) !== text;
}

//#endregion
//#region src/invoke.ts
const WRITE_OPERATIONS = new Set([
	"remember_memory",
	"capture_content_source",
	"capture_working_note",
	"record_task_outcome",
	"revise_memory_entry",
	"retire_memory_entry",
	"replace_artifact",
	"change_atomic_memory_lifecycle",
	"activate_handoff",
	"commit_handoff",
	"generate_experience",
	"generate_skill"
]);
function operationMutates(id) {
	return WRITE_OPERATIONS.has(id);
}
function hasSecret(value) {
	if (typeof value === "string") return containsSecret(value);
	if (Array.isArray(value)) return value.some(hasSecret);
	return Boolean(value && typeof value === "object" && Object.values(value).some(hasSecret));
}
function errorResult(error) {
	if (error instanceof MemoryOperationError) return {
		ok: false,
		code: error.code,
		message: error.message
	};
	if (error instanceof ServerResponseError) {
		if (error.statusCode === 422 && error.code === "legacy_memory_operation_unsupported") return {
			ok: false,
			code: error.code,
			message: "This request uses the unsupported legacy Memory collection protocol.",
			recovery: memoryProtocolRecovery("opencode"),
			status: 422,
			request_id: error.requestId
		};
		if (error.statusCode === 401) return {
			ok: false,
			code: "authentication_failed",
			message: "PowerContext authentication failed.",
			status: 401
		};
		if (error.statusCode === 409) return {
			ok: false,
			code: error.code ?? "conflict",
			message: error.serverMessage ?? "Citation conflict; refresh and retry once.",
			status: 409,
			request_id: error.requestId
		};
		return {
			ok: false,
			code: error.code ?? (error.statusCode === 404 ? "not_found" : "invalid_request"),
			message: error.serverMessage ?? `PowerContext returned HTTP ${error.statusCode}.`,
			status: error.statusCode,
			request_id: error.requestId
		};
	}
	if (error instanceof UnknownOperationError) return {
		ok: false,
		code: "unknown_operation",
		message: error.message
	};
	if (error instanceof InvalidResponseError) return {
		ok: false,
		code: "invalid_response",
		message: error.message
	};
	return {
		ok: false,
		code: "unavailable",
		message: "PowerContext is unavailable; continue the task."
	};
}
function unknownWriteOutcome(operationId) {
	if (operationId === "generate_experience" || operationId === "generate_skill") return {
		ok: false,
		code: "unknown_write_outcome",
		message: "Generation timed out. Use pc_review_list with status \"pending\" and again with status \"approved\" to check for the candidate. Empty results leave the write outcome unknown. Retrying may create a duplicate."
	};
	if (operationId === "activate_handoff") return {
		ok: false,
		code: "unknown_write_outcome",
		message: "Handoff activation timed out. Its boundary may already be consumed and a Draft may exist. Do not retry activation for this boundary."
	};
}
function scopedPayload(operationId, payload, scopeId) {
	const mode = OPERATIONS[operationId].scopeMode;
	return mode === "selection" ? {
		...payload,
		selection: {
			mode: "exact",
			scope_ids: [scopeId]
		}
	} : mode === "current" || operationId === "get_atomic_memory_state" ? {
		...payload,
		scope_id: scopeId
	} : payload;
}
async function invokeOperation(client, operationId, payload, scopeId, signal) {
	const body = scopedPayload(operationId, payload, scopeId);
	if (operationMutates(operationId) && hasSecret(body)) return {
		ok: false,
		code: "secret_rejected",
		message: "Refused to send secret-like content to PowerContext."
	};
	try {
		const result = await requestMemoryOperation(client, operationId, body, scopeId, signal) ?? await client.request(operationId, body, signal);
		return {
			ok: true,
			status: result.status,
			request_id: result.requestId,
			...result.etag === void 0 ? {} : { etag: result.etag },
			data: result.value
		};
	} catch (error) {
		if (error instanceof RequestTimeoutError) return unknownWriteOutcome(operationId) ?? errorResult(error);
		return errorResult(error);
	}
}

//#endregion
//#region src/commands.ts
const PC_COMMAND_USAGE = "doctor | search <query> | remember <text> | flush | review | stats | capabilities | skills scan";
function formatResult(result) {
	return JSON.stringify(result, null, 2);
}
function asResult(result) {
	return {
		kind: result.ok ? "success" : "error",
		text: formatResult(result)
	};
}
async function call(runtime, scopeId, operationId, payload, signal) {
	return asResult(await invokeOperation(runtime.client, operationId, payload, scopeId, signal));
}
async function handleReview(tokens, runtime, scopeId, signal) {
	const action = tokens[1];
	if (!action) return call(runtime, scopeId, "list_candidates", { status: "pending" }, signal);
	if (action === "approve") {
		const candidateId = tokens[2];
		const version = Number(tokens[3]);
		if (!candidateId || !Number.isInteger(version)) return {
			kind: "error",
			text: "Usage: /pc review approve <candidate_id> <expected_version>"
		};
		return call(runtime, scopeId, "approve_candidate", {
			candidate_id: candidateId,
			expected_version: version
		}, signal);
	}
	if (action === "reject") {
		const candidateId = tokens[2];
		const version = Number(tokens[3]);
		const reason = tokens.slice(4).join(" ");
		if (!candidateId || !Number.isInteger(version) || !reason) return {
			kind: "error",
			text: "Usage: /pc review reject <candidate_id> <expected_version> <reason>"
		};
		return call(runtime, scopeId, "reject_candidate", {
			candidate_id: candidateId,
			expected_version: version,
			reason
		}, signal);
	}
	return {
		kind: "error",
		text: "Usage: /pc review [approve|reject] ..."
	};
}
async function handleDoctor(runtime, scopeId, signal) {
	const live = await invokeOperation(runtime.client, "get_liveness", {}, scopeId, signal);
	const ready = await invokeOperation(runtime.client, "get_readiness", {}, scopeId, signal);
	const info = await invokeOperation(runtime.client, "get_server_info", {}, scopeId, signal);
	const memory = info.ok ? memoryProtocolCheck(info.data?.feature_contracts, "server-info", "opencode") : {
		...info,
		recovery: "Memory compatibility is unverified. Check the discovery endpoint and its permissions. " + memoryProtocolRecovery("opencode")
	};
	const ok = live.ok && ready.ok && memory.ok;
	return {
		kind: ok ? "success" : "error",
		text: formatResult({
			ok,
			data: {
				live,
				ready,
				memory
			}
		})
	};
}
async function handlePcCommand(rawInput, runtime, scopeId, signal) {
	const tokens = rawInput.trim().split(/\s+/).filter(Boolean);
	const command = tokens[0];
	if (!command) return {
		kind: "success",
		text: `scope=${scopeId}\nbaseUrl=${runtime.config.baseUrl}\nUse /pc doctor to check Server readiness.`
	};
	if (command === "doctor") return handleDoctor(runtime, scopeId, signal);
	if (command === "search") {
		const query = tokens.slice(1).join(" ");
		if (!query) return {
			kind: "error",
			text: "Usage: /pc search <query>"
		};
		return call(runtime, scopeId, "search_memory", {
			query,
			limit: 8,
			mode: "auto"
		}, signal);
	}
	if (command === "remember") {
		const text = tokens.slice(1).join(" ");
		if (!text) return {
			kind: "error",
			text: "Usage: /pc remember <text>"
		};
		return call(runtime, scopeId, "remember_memory", {
			kind: "agent-note",
			text
		}, signal);
	}
	if (command === "flush") return call(runtime, scopeId, "flush_memory", {}, signal);
	if (command === "review") return handleReview(tokens, runtime, scopeId, signal);
	if (command === "stats") return call(runtime, scopeId, "get_stats", {}, signal);
	if (command === "capabilities") return call(runtime, scopeId, "get_capabilities", {}, signal);
	if (command === "skills") {
		if (tokens[1] === "scan") return call(runtime, scopeId, "scan_external_skills", {}, signal);
		return {
			kind: "error",
			text: "Usage: /pc skills scan"
		};
	}
	return {
		kind: "error",
		text: `Unknown /pc subcommand. Try ${PC_COMMAND_USAGE}.`
	};
}

//#endregion
//#region src/config.ts
const DEFAULTS = {
	baseUrl: "http://127.0.0.1:8000",
	allowInsecureHttp: false,
	scopeId: void 0,
	authorization: void 0,
	promptRecall: true,
	gatewayProvider: void 0,
	capturePrompts: true,
	requestTimeoutMs: 3e3,
	generationTimeoutMs: 6e4,
	httpBudgetMs: 6e3,
	maxBytes: 8e3,
	flushOnCapture: false,
	flushMaxCalls: 4
};
function envString(env, name) {
	return env[name]?.trim() || void 0;
}
function contextAssembly(raw) {
	if (raw === void 0) return void 0;
	let value;
	try {
		value = JSON.parse(raw);
	} catch {
		throw new Error("PowerContext context assembly must be a JSON object");
	}
	if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("PowerContext context assembly must be a JSON object");
	return value;
}
function envBoolean(env, name) {
	const value = envString(env, name)?.toLowerCase();
	if (!value) return void 0;
	if ([
		"1",
		"true",
		"yes",
		"on"
	].includes(value)) return true;
	if ([
		"0",
		"false",
		"no",
		"off"
	].includes(value)) return false;
	throw new Error(`${name} must be a boolean`);
}
function envInteger(env, name, fallback, minimum, maximum) {
	const raw = envString(env, name);
	if (!raw) return fallback;
	const value = Number(raw);
	if (!Number.isInteger(value) || value < minimum || value > maximum) throw new Error(`${name} must be an integer between ${minimum} and ${maximum}`);
	return value;
}
function resolveConfig(env = process.env) {
	const transport = resolveTransport("opencode", env, void 0, void 0, DEFAULTS.baseUrl);
	const requestTimeoutMs = envInteger(env, "POWERCONTEXT_OPENCODE_REQUEST_TIMEOUT_MS", DEFAULTS.requestTimeoutMs, 50, 3e4);
	const generationTimeoutMs = envInteger(env, "POWERCONTEXT_OPENCODE_GENERATION_TIMEOUT_MS", DEFAULTS.generationTimeoutMs, 1e3, 3e5);
	const httpBudgetMs = envInteger(env, "POWERCONTEXT_OPENCODE_HTTP_BUDGET_MS", DEFAULTS.httpBudgetMs, 100, 6e4);
	if (requestTimeoutMs > httpBudgetMs) throw new Error("POWERCONTEXT_OPENCODE_REQUEST_TIMEOUT_MS must not exceed POWERCONTEXT_OPENCODE_HTTP_BUDGET_MS");
	return {
		contextAssembly: contextAssembly(envString(env, "POWERCONTEXT_OPENCODE_CONTEXT_ASSEMBLY")),
		baseUrl: transport.baseUrl,
		allowInsecureHttp: transport.allowInsecureHttp,
		scopeId: envString(env, "POWERCONTEXT_OPENCODE_SCOPE_ID"),
		authorization: envString(env, "POWERCONTEXT_OPENCODE_AUTHORIZATION") ?? storedAuthorization("opencode", env, transport.baseUrl),
		promptRecall: envBoolean(env, "POWERCONTEXT_OPENCODE_PROMPT_RECALL") ?? DEFAULTS.promptRecall,
		gatewayProvider: envString(env, "POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER"),
		capturePrompts: envBoolean(env, "POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS") ?? DEFAULTS.capturePrompts,
		requestTimeoutMs,
		generationTimeoutMs,
		httpBudgetMs,
		maxBytes: envInteger(env, "POWERCONTEXT_OPENCODE_MAX_BYTES", DEFAULTS.maxBytes, 512, 32768),
		flushOnCapture: envBoolean(env, "POWERCONTEXT_OPENCODE_FLUSH_ON_CAPTURE") ?? DEFAULTS.flushOnCapture,
		flushMaxCalls: envInteger(env, "POWERCONTEXT_OPENCODE_FLUSH_MAX_CALLS", DEFAULTS.flushMaxCalls, 1, 16)
	};
}

//#endregion
//#region src/git-worktree.ts
const SHARED_WORKSPACE_INTEGRATION = "shared";
const GIT_ARGUMENTS = [
	"rev-parse",
	"--show-toplevel",
	"--path-format=absolute",
	"--git-dir",
	"--git-common-dir"
];
const UNKNOWN_FORMAT = "\n--path-format=absolute";
const BARE_ARGUMENTS = ["rev-parse", "--is-bare-repository"];
const runGit = promisify(execFile);
/**
* Return the paths whose workspace bindings apply to `directory`, the worktree's own first.
*
* The first path is the one the host has always keyed: with `gitRoot`, the Git top level as Git prints it, or
* `directory` outside a work tree; otherwise `directory` itself. In a linked worktree of a non-bare repository, a
* second path follows from the main worktree: its root with `gitRoot`, otherwise the path at `directory`'s position in
* it. Each host keys both paths the way it keys the first, so the second matches a binding made in the main checkout,
* and resolves them in this order, so the worktree's own binding wins. Binding and clearing use only the first.
*
* A linked worktree's Git directory differs from the common directory, and its main worktree is the parent of the
* common directory when that directory is named `.git` and Git confirms that the repository is not bare. A main
* checkout, including one whose Git directory is separate, gets no second path, and neither do bare repositories,
* including one in a directory named `.git`, and submodules. A linked worktree of a checkout with a separate Git
* directory falls back to the parent of that directory, since Git records no other main worktree. A second path that
* is the same directory as `directory` is left out. Both Git calls together stay within `timeout`.
*/
/** Normalize Windows extended-length prefixes and drive-letter casing so Python and Node.js hash identical paths. */
function normalizeWindowsRealPath(value, win32) {
	if (!(win32 === void 0 ? process.platform === "win32" : win32)) return value;
	let resolved = value;
	if (resolved.slice(0, 8).toUpperCase() === "\\\\?\\UNC\\") resolved = "\\\\" + resolved.slice(8);
	else if (resolved.slice(0, 4) === "\\\\?\\" && /^[A-Za-z]:/u.test(resolved.slice(4, 6))) resolved = resolved.slice(4);
	if (/^[a-z]:/u.test(resolved)) resolved = resolved.slice(0, 1).toUpperCase() + resolved.slice(1);
	return resolved;
}
/** Return the OS-canonical real path of an existing `directory`, or `undefined` when unavailable. */
function realWorkspacePath(directory) {
	if (!directory) return void 0;
	let expanded = directory;
	if (expanded === "~" || expanded.startsWith("~/") || expanded.startsWith("~\\")) {
		const home = homedir();
		expanded = expanded === "~" ? home : join(home, expanded.slice(2));
	}
	const input = isAbsolute(expanded) ? expanded : process.cwd() + sep + expanded;
	try {
		const resolved = realpathSync.native(input);
		if (!statSync(resolved).isDirectory()) return void 0;
		return normalizeWindowsRealPath(resolved);
	} catch {
		return;
	}
}
/** Return the lowercase hex SHA-256 of the UTF-8 canonical real path of an existing `directory`. */
function workspaceIdentity(directory) {
	const canonical = realWorkspacePath(directory);
	if (canonical === void 0) return void 0;
	if (/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(canonical)) return void 0;
	return createHash("sha256").update(canonical, "utf8").digest("hex");
}
function guardedGitTop(directory, top) {
	if (!top) return "";
	const topReal = realWorkspacePath(top);
	if (topReal === void 0) return "";
	if (topReal !== realWorkspacePath(directory) && (dirname(topReal) === topReal || topReal === realWorkspacePath(homedir()))) return "";
	return top;
}
/**
* Return `[sharedRoot, hostPath]` pairs for `directory` and, in a linked worktree, its main checkout.
*
* `sharedRoot` is always the Git top level inside a work tree (unless guarded by home/filesystem-root rules), or
* `directory` outside Git. When the shared guard blocks Git root climbing in a linked worktree, the main-checkout
* fallback still preserves `hostPath` with an empty `sharedRoot`. `hostPath` preserves the host's legacy rule from
* the same Git invocation, and is omitted when the main-checkout counterpart is unavailable or links back to
* `directory`.
*/
async function workspaceLocations(directory, gitRoot, timeout) {
	const deadline = Date.now() + timeout;
	const [sharedRawTop = "", legacyRawTop = "", gitDir = "", common = ""] = gitPaths(await gitOutput(directory, GIT_ARGUMENTS, timeout));
	const top = guardedGitTop(directory, sharedRawTop);
	const sharedOwn = top || directory;
	const hostOwn = gitRoot ? legacyRawTop || directory : directory;
	if (!sharedRawTop || !common) return [[sharedOwn, hostOwn]];
	const sharedMain = mainWorktreeRoot(sharedRawTop, gitDir, common);
	const legacyMain = mainWorktreeRoot(legacyRawTop, gitDir, common);
	if (sharedMain === void 0 && legacyMain === void 0) return [[sharedOwn, hostOwn]];
	if ((await gitOutput(directory, [
		"--git-dir",
		common,
		...BARE_ARGUMENTS
	], deadline - Date.now())).trim() !== "false") return [[sharedOwn, hostOwn]];
	const hostMain = legacyMain === void 0 ? void 0 : gitRoot ? legacyMain : mainWorktreeSubdir(directory, legacyRawTop, legacyMain);
	const sharedSecond = !top || sharedMain === void 0 ? "" : sharedMain;
	if (!sharedSecond && hostMain === void 0) return [[sharedOwn, hostOwn]];
	return hostMain === void 0 ? [[sharedOwn, hostOwn], [sharedSecond]] : [[sharedOwn, hostOwn], [sharedSecond, hostMain]];
}
function existingDirectory(directory) {
	if (!directory) return false;
	try {
		return statSync(directory, { throwIfNoEntry: false })?.isDirectory() === true;
	} catch {
		return false;
	}
}
async function gitOutput(directory, args, timeout) {
	if (timeout <= 0 || !existingDirectory(directory)) return "";
	try {
		return (await runGit("git", [
			"-C",
			directory,
			...args
		], {
			encoding: "utf8",
			timeout,
			windowsHide: true
		})).stdout;
	} catch {
		return "";
	}
}
function gitPaths(output) {
	const lines = output.replace(/\r\n/gu, "\n").replace(/\n+$/u, "");
	const commonSplit = lines.lastIndexOf("\n");
	const rest = commonSplit < 0 ? "" : lines.slice(0, commonSplit);
	const gitDirSplit = rest.lastIndexOf("\n");
	const head = gitDirSplit < 0 ? "" : rest.slice(0, gitDirSplit);
	if (head.endsWith(UNKNOWN_FORMAT)) {
		const rawHead = head.slice(0, -23);
		return [
			rawHead.replace(/\r+$/u, ""),
			rawHead.trim(),
			"",
			""
		];
	}
	return [
		head.replace(/\r+$/u, ""),
		head.trim(),
		rest.slice(gitDirSplit + 1),
		lines.slice(commonSplit + 1)
	];
}
function mainWorktreeRoot(top, gitDir, common) {
	if (!top || !gitDir || !common || !isAbsolute(gitDir) || !isAbsolute(common)) return void 0;
	const commonDirectory = realPath(common);
	if (realPath(gitDir) === commonDirectory || basename(commonDirectory) !== ".git") return void 0;
	const mainRoot = dirname(commonDirectory);
	return mainRoot === realPath(top) ? void 0 : mainRoot;
}
function mainWorktreeSubdir(directory, top, mainRoot) {
	if (!top) return void 0;
	const position = relative(realPath(top), realPath(directory));
	if (position === ".." || position.startsWith(".." + sep) || isAbsolute(position)) return void 0;
	const main = join(mainRoot, position);
	return realPath(main) === realPath(directory) ? void 0 : main;
}
function realPath(path) {
	try {
		return realpathSync(path);
	} catch {
		return resolve(path);
	}
}

//#endregion
//#region src/scope.ts
const GIT_TIMEOUT_MS = 500;
function sessionBindingKey(sessionID) {
	return {
		integration: "opencode",
		kind: "session",
		external_id: sessionID
	};
}
function legacyWorkspaceBindingKey(cwd) {
	return {
		integration: "opencode",
		kind: "workspace",
		external_id: createHash("sha256").update(resolve(cwd)).digest("hex")
	};
}
/** Return the workspace keys that resolution tries in order, shared before legacy at both checkout levels. */
async function workspaceBindingKeys(cwd) {
	const keys = [];
	for (const [sharedRoot = cwd, hostPath] of await workspaceLocations(cwd, false, GIT_TIMEOUT_MS)) {
		const externalId = workspaceIdentity(sharedRoot);
		if (externalId !== void 0) keys.push({
			integration: SHARED_WORKSPACE_INTEGRATION,
			kind: "workspace",
			external_id: externalId
		});
		if (hostPath !== void 0) keys.push(legacyWorkspaceBindingKey(hostPath));
	}
	return keys;
}
async function resolveScopeId(client, input, signal) {
	const sessionID = input.sessionID?.trim();
	const cwd = input.cwd?.trim();
	const bindingKeys = [];
	if (sessionID) bindingKeys.push(sessionBindingKey(sessionID));
	if (cwd) bindingKeys.push(...await workspaceBindingKeys(cwd));
	const value = (await client.request("resolve_scope_binding", {
		explicit_scope_id: input.configuredScopeId,
		binding_keys: bindingKeys
	}, signal)).value;
	const scopeId = value && typeof value === "object" ? value.scope_id : void 0;
	if (typeof scopeId !== "string" || !scopeId.trim()) throw new Error("PowerContext returned an invalid Scope");
	const resolved = scopeId.trim();
	if (input.persistSession && !input.configuredScopeId && sessionID) try {
		await client.request("set_scope_binding", {
			key: sessionBindingKey(sessionID),
			scope_id: resolved
		}, signal);
	} catch (error) {
		if (!(error instanceof ServerResponseError && error.statusCode === 403 && error.code === "forbidden")) throw error;
	}
	return resolved;
}

//#endregion
//#region src/tui.tsx
const COMMAND_NAME = "powercontext.pc";
const STATUS_REFRESH_MS = 3e4;
const STATUS_TIMEOUT_MS = 3e3;
function v1Host(api) {
	return {
		signal: api.lifecycle.signal,
		colors: () => api.theme.current,
		directory(sessionID) {
			if (sessionID) {
				const directory = api.state.session.get(sessionID)?.directory?.trim();
				if (directory) return directory;
			}
			return api.state.path.directory?.trim() || void 0;
		},
		sessionID() {
			const route = api.route.current;
			if (route.name === "session" && "params" in route && route.params && typeof route.params.sessionID === "string") return route.params.sessionID;
		},
		show(result) {
			const DialogAlert = api.ui.DialogAlert;
			api.ui.dialog.setSize("large");
			api.ui.dialog.replace(() => DialogAlert({
				title: resultTitle(result),
				message: result.text,
				onConfirm: () => api.ui.dialog.clear()
			}));
		}
	};
}
function v2Host(context, signal) {
	return {
		signal,
		colors: () => context.theme,
		directory(sessionID) {
			if (sessionID) {
				const directory = context.data.session.get(sessionID)?.location?.directory?.trim();
				if (directory) return directory;
			}
			return context.location?.directory?.trim() || void 0;
		},
		sessionID() {
			const route = context.ui.router.current();
			return route.type === "session" && typeof route.sessionID === "string" ? route.sessionID : void 0;
		},
		show(result) {
			context.ui.dialog.alert({
				title: resultTitle(result),
				message: result.text
			}).catch(() => void 0);
		}
	};
}
function resultTitle(result) {
	return result.kind === "success" ? "PowerContext" : "PowerContext error";
}
function compactTokens(value) {
	const absolute = Math.abs(value);
	const format = (scaled, suffix) => {
		const digits = scaled < 10 ? 1 : 0;
		return `${scaled.toFixed(digits).replace(/\.0$/, "")}${suffix}`;
	};
	if (absolute >= 1e6) return format(value / 1e6, "m");
	if (absolute >= 1e3) return format(value / 1e3, "k");
	return String(value);
}
function tokenTotals(value) {
	if (!value || typeof value !== "object") return void 0;
	const recall = value.recall;
	if (!recall || typeof recall !== "object") return void 0;
	const totals = recall.totals;
	if (!totals || typeof totals !== "object") return void 0;
	const candidate = totals;
	const preparations = candidate.preparations;
	const ready = candidate.ready_preparations;
	const comparable = candidate.comparable_preparations;
	const baseline = candidate.baseline_tokens;
	const recalled = candidate.recalled_tokens;
	const reduction = candidate.token_reduction;
	if (!Number.isInteger(preparations) || Number(preparations) < 0 || !Number.isInteger(ready) || Number(ready) < 0 || !Number.isInteger(comparable) || Number(comparable) < 0 || !Number.isInteger(baseline) || Number(baseline) < 0 || !Number.isInteger(recalled) || Number(recalled) < 0 || !Number.isInteger(reduction)) return void 0;
	return {
		preparations: Number(preparations),
		ready_preparations: Number(ready),
		comparable_preparations: Number(comparable),
		baseline_tokens: Number(baseline),
		recalled_tokens: Number(recalled),
		token_reduction: Number(reduction)
	};
}
function reductionOf(value) {
	return tokenTotals(value)?.token_reduction;
}
function savingsPhrase(reduction, suffix) {
	if (reduction === void 0) return `no data ${suffix}`;
	const amount = compactTokens(Math.abs(reduction));
	return `${reduction >= 0 ? "saved" : "cost"} ${amount} ${suffix}`;
}
function savingsColor(reduction, host) {
	if (reduction === void 0 || reduction === 0) return host.colors().textMuted;
	return reduction > 0 ? host.colors().success : host.colors().error;
}
function formatPowerContextStatus(today, month) {
	return `PC online · ${savingsPhrase(reductionOf(today), "today")} · ${savingsPhrase(reductionOf(month), "in 30d")}`;
}
const FAILURE_LABELS = {
	authentication_failed: "PC auth failed",
	version_mismatch: "PC version mismatch",
	server_unavailable: "PC offline · run powercontext doctor",
	invalid_response: "PC invalid response"
};
function failureLabel(outcome) {
	return FAILURE_LABELS[outcome];
}
var StatusTimeoutError = class extends Error {
	constructor() {
		super("PowerContext status timed out");
		this.name = "StatusTimeoutError";
	}
};
function httpOutcome(status, code) {
	if (status === 401) return "authentication_failed";
	if (status === 404 && code === void 0) return "version_mismatch";
	if (status === 503) return "server_unavailable";
	return "invalid_response";
}
function requestFailureOutcome(error) {
	if (error instanceof StatusTimeoutError) return "server_unavailable";
	if (error instanceof ServerResponseError) return httpOutcome(error.statusCode, error.code);
	if (error instanceof UnavailableError) return "server_unavailable";
	return "invalid_response";
}
async function loadStats(client, period, scopeId, signal) {
	return (await client.request("get_stats", scopedPayload("get_stats", { period }, scopeId), signal)).value;
}
function textNode(text, color, onMouseUp) {
	const node = createElement("text");
	setProp(node, "fg", color);
	if (onMouseUp) setProp(node, "onMouseUp", onMouseUp);
	insert(node, text);
	return node;
}
function withTimeout(promise, timeoutMs) {
	return new Promise((resolve$1, reject) => {
		const timer = setTimeout(() => reject(new StatusTimeoutError()), timeoutMs);
		promise.then((value) => {
			clearTimeout(timer);
			resolve$1(value);
		}, (error) => {
			clearTimeout(timer);
			reject(error);
		});
	});
}
async function loadStatuslineStatus(runtime, sessionID, cwd, signal) {
	if (!cwd && !runtime.config.scopeId) return {
		connected: false,
		label: "PC unavailable"
	};
	let scopeId;
	try {
		scopeId = await withTimeout(resolveScopeId(runtime.client, {
			cwd,
			sessionID,
			configuredScopeId: runtime.config.scopeId
		}, signal), STATUS_TIMEOUT_MS);
	} catch (error) {
		return {
			connected: false,
			label: failureLabel(requestFailureOutcome(error))
		};
	}
	try {
		const [today, month] = await Promise.all([withTimeout(loadStats(runtime.client, "today", scopeId, signal), STATUS_TIMEOUT_MS), withTimeout(loadStats(runtime.client, "30d", scopeId, signal), STATUS_TIMEOUT_MS)]);
		const todayTotals = tokenTotals(today);
		const monthTotals = tokenTotals(month);
		if (!todayTotals || !monthTotals) return {
			connected: false,
			label: failureLabel("invalid_response")
		};
		return {
			connected: true,
			label: formatPowerContextStatus(today, month),
			todayReduction: todayTotals.token_reduction,
			monthReduction: monthTotals.token_reduction
		};
	} catch (error) {
		return {
			connected: false,
			label: failureLabel(requestFailureOutcome(error))
		};
	}
}
function tokenSavingsView(host, runtime, sessionID) {
	const [state, setState] = createSignal({
		connected: false,
		label: "PC offline"
	});
	const controller = new AbortController();
	let disposed = false;
	const root = createElement("box");
	setProp(root, "flexDirection", "row");
	setProp(root, "gap", 1);
	setProp(root, "alignItems", "center");
	const loadStatus = () => loadStatuslineStatus(runtime, sessionID, host.directory(sessionID), combineSignals([host.signal, controller.signal]));
	const refresh = () => {
		withTimeout(loadStatus(), STATUS_TIMEOUT_MS * 2 + 1e3).then((value) => {
			if (!disposed) setState(value);
		}, () => {
			if (!disposed) setState({
				connected: false,
				label: failureLabel("server_unavailable")
			});
		});
	};
	insert(root, () => {
		const current = state();
		const colors = host.colors();
		const connectionColor = current.connected ? colors.success : colors.error;
		if (!current.connected) return [textNode("●", connectionColor, () => void refresh()), textNode(current.label, colors.textMuted)];
		return [
			textNode("●", connectionColor, () => void refresh()),
			textNode("PC online · ", colors.textMuted),
			textNode(savingsPhrase(current.todayReduction, "today"), savingsColor(current.todayReduction, host)),
			textNode(" · ", colors.textMuted),
			textNode(savingsPhrase(current.monthReduction, "in 30d"), savingsColor(current.monthReduction, host))
		];
	});
	refresh();
	const timer = setInterval(() => void refresh(), STATUS_REFRESH_MS);
	onCleanup(() => {
		disposed = true;
		clearInterval(timer);
		controller.abort();
	});
	return root;
}
async function runCommand(host, runtime, rawInput) {
	try {
		const sessionID = host.sessionID();
		const cwd = host.directory(sessionID);
		if (!cwd && !runtime.config.scopeId) {
			host.show({
				kind: "error",
				text: "PowerContext could not resolve the current OpenCode project directory."
			});
			return;
		}
		const scopeId = await resolveScopeId(runtime.client, {
			cwd,
			sessionID,
			configuredScopeId: runtime.config.scopeId
		}, host.signal);
		host.show(await handlePcCommand(rawInput, runtime, scopeId, host.signal));
	} catch {
		host.show({
			kind: "error",
			text: "PowerContext is unavailable; continue normal work."
		});
	}
}
function showCommandPrompt(api, host, runtime) {
	const DialogPrompt = api.ui.DialogPrompt;
	api.ui.dialog.setSize("large");
	api.ui.dialog.replace(() => DialogPrompt({
		title: "PowerContext /pc",
		placeholder: PC_COMMAND_USAGE,
		onConfirm: (value) => {
			api.ui.dialog.clear();
			runCommand(host, runtime, value);
		},
		onCancel: () => api.ui.dialog.clear()
	}));
}
function createRuntime() {
	const config = resolveConfig();
	return {
		config,
		client: new PowerContextClient({
			baseUrl: config.baseUrl,
			allowInsecureHttp: config.allowInsecureHttp,
			authorization: config.authorization,
			requestTimeoutMs: config.requestTimeoutMs
		})
	};
}
const PowerContextTuiPlugin = async (api) => {
	let runtime;
	try {
		runtime = createRuntime();
	} catch (error) {
		api.ui.toast({
			variant: "error",
			title: "PowerContext",
			message: `configuration rejected: ${String(error)}`
		});
		return;
	}
	const host = v1Host(api);
	api.keymap.registerLayer({ commands: [{
		name: COMMAND_NAME,
		title: "PowerContext command",
		category: "PowerContext",
		namespace: "palette",
		slashName: "pc",
		slashAliases: ["powercontext"],
		run: () => showCommandPrompt(api, host, runtime)
	}] });
	api.slots.register({
		order: 50,
		slots: { session_prompt_right(_context, props) {
			return tokenSavingsView(host, runtime, props.session_id);
		} }
	});
};
async function PowerContextTuiSetup(context) {
	let runtime;
	try {
		runtime = createRuntime();
	} catch (error) {
		context.ui.toast.show({
			variant: "error",
			title: "PowerContext",
			message: `configuration rejected: ${String(error)}`
		});
		return;
	}
	const lifecycle = new AbortController();
	const host = v2Host(context, lifecycle.signal);
	context.keymap.layer(() => ({
		mode: "global",
		commands: [{
			id: COMMAND_NAME,
			title: "PowerContext command",
			group: "PowerContext",
			palette: true,
			slash: {
				name: "pc",
				aliases: ["powercontext"]
			},
			run: () => {
				context.ui.dialog.prompt({
					title: "PowerContext /pc",
					placeholder: PC_COMMAND_USAGE
				}).then((value) => {
					if (value !== void 0) runCommand(host, runtime, value);
				}, () => void 0);
			}
		}]
	}));
	const release = context.ui.slot({
		append: "prompt.footer.status",
		render: (input) => input.sessionID ? tokenSavingsView(host, runtime, input.sessionID) : null
	});
	return () => {
		release();
		lifecycle.abort();
	};
}
const plugin = {
	id: `${PLUGIN_NAME}-tui`,
	tui: PowerContextTuiPlugin,
	setup: PowerContextTuiSetup
};
var tui_default = plugin;

//#endregion
export { PowerContextTuiPlugin, PowerContextTuiSetup, tui_default as default, failureLabel, formatPowerContextStatus, loadStatuslineStatus, withTimeout };
