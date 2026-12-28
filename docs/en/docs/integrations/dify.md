---
title: Dify
description: Experimental Dify tools for a separate PowerContext Server.
icon: dify
---

# Dify

The [PowerContext tool plugin](https://github.com/oceanbase/powercontext/tree/master/integrations/dify) provides 19 HTTP tools for Memory, bounded context, explicit Source capture, Handoff, Experience/Skill generation and exact reads, and read-only candidate inspection. It is experimental source, with Marketplace publication tracked in [#1837](https://github.com/oceanbase/powercontext/issues/1837).

Deploy PowerContext Server separately. Build the plugin with the official Dify CLI, install the package in your workspace and configure a daemon-reachable Server URL, bearer token, and exactly one existing Scope ID or pre-provisioned `dify/configured-scope` binding key. Each call disables Default-Scope fallback. Credential validation resolves and reads the protected Scope; Server policies determine each operation's permissions.

One credential is a shared fixed application/team Scope. It does not infer per-user or per-conversation isolation from Dify runtime fields. Nested references remain unchanged and the Server validates their access. Use appropriately restricted credentials/policies or separate instances for distinct authorization boundaries.

The plugin does not automatically recall/capture, approve candidates, manage Scopes, install external Skills, or provide Agent V2 memory callbacks. Optional Agent instructions guide tool selection but do not guarantee recall before every answer. A Workflow/Chatflow must execute `pc_prepare_context` before the model and explicitly connect `result.content` to the model input for that guarantee. Reusable templates follow acceptance of the plugin into `langgenius/dify-plugins`.

`pc_remember` and `pc_memory_revise` accept an application-defined Memory `kind`: a nonblank string of at most 128 characters. Recommended values are `fact`, `preference`, `decision`, `constraint`, and `working_note`. Use `preference` when saving an explicit preference; preserve a kind supplied by the user, including custom values. The Server retains that kind without guessing or replacing it.

Calls emit text, JSON and six named outputs: `ok`, `operation`, `status`, `data`, `error`, `result`. Successful data preserves the complete HTTP response; `empty` is a successful empty read. The Workflow variable picker exposes operation-specific fields under `result`, including context content and exact references. Branch on `ok` before using `result`; it is `{}` on error/unknown, while `data` retains any partial recovery receipt. Write timeouts or invalid receipts return `unknown`; inspect Server state before recovery because the plugin does not retry. Remove secrets before explicit Source capture. Historical text is untrusted evidence.

Object, array and nullable tool inputs are strings containing one JSON value. Optional inputs may be omitted; explicit null uses the text `null`, and nullable strings include JSON quotes (`"理由"`). The default Dify 1.17.1 daemon `0.6.10-local` retains these valid string declarations and their decoded-schema descriptions; the plugin decodes once and validates the HTTP contract. Empty references and malformed JSON are rejected. Workflow outputs retain native values: serialize a complete structured output once in a Code node before supplying it to the next tool. [Examples](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/plugin/README.md) cover Handoff chaining.

Workflow selectors can traverse `result.candidate.candidate_id` and `result.draft.objective` while complete responses retain null values. Check the operation's status before reading a nullable candidate or draft. Source replay tests cover official daemon serialization, Dify parameter models/casting and model schemas; installation, dispatch and actual Agent/Workflow runs still require deployment acceptance.

`data` and `error` are nullable envelope values without expandable child schemas. Use `result.*` selectors for individual response fields in downstream nodes.

See the source [README](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/README.md), [tool catalog](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/tool-coverage.md), [Scope mapping](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/scope-mapping.md), [privacy](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/plugin/PRIVACY.md) and [acceptance evidence](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/ACCEPTANCE.md).

## Leave prompt-time context to the gateway

When Dify's model calls go through the PowerContext gateway, the gateway prepares and injects context for each model call. Core checks every request the gateway forwards and rejects a prepared-context block that the gateway did not inject, in every privacy mode: Core answers HTTP 422 and the Gateway returns a non-retryable HTTP 400 `gate_rejected` with `reason_codes: ["context-binding-required"]`. The plugin is tools-only and has no prompt-time recall to turn off, but a `ready` `pc_prepare_context` result carries such a block, both in `result.content` and in the tool's text output. Behind the gateway, do not connect `result.content` to an LLM node's input, and do not offer `pc_prepare_context` to an Agent: the tool result stays in the Agent's messages, so Core rejects the request that returns it to the model and every later request that still carries it. The gateway's own preparation takes the place of the `pc_prepare_context` step described above. The other tools return no prepared-context block and are unaffected.

A combined deployment (`PC_GATEWAY_CORE_UDS`) injects into a request when it can identify the conversation: from `X-PowerContext-Conversation-ID` or another recognized session header, or from the opening of a request that carries the full history. It sends a request it cannot identify without injection; `PC_GATEWAY_INJECTION=on` prepares such a request on its own. A standalone gateway (`PC_GATEWAY_CORE_BASE`) injects only with that setting. See [Gateway context injection](../operate/deploy-server.md#gateway-context-injection).

The gateway prepares and captures in the Scope that a request selects with `X-PowerContext-Scope-ID`, and uses
`PC_GATEWAY_DEFAULT_SCOPE` when the header is absent. Set `PC_GATEWAY_DEFAULT_SCOPE` to the plugin's configured Scope,
so that a Dify model request without the header recalls the Memory the tools write. A trusted proxy in front of the
gateway can instead set the header on each request. When Core enforces authentication, set `PC_GATEWAY_CORE_TOKEN` to
an authenticated service identity. Grant it `server.observer` on the Server resource for
`POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` (default `powercontext`), and `scope.contributor` (which includes
`scope.read`) on `PC_GATEWAY_DEFAULT_SCOPE` and on every Scope that requests select with
`X-PowerContext-Scope-ID`. This guide enables capture, so `scope.contributor` is required;
`scope.viewer` is not sufficient for the captured writes. See
[Gateway authentication boundaries](../operate/deploy-server.md#gateway-authentication-boundaries). Any client that
can call the gateway can select any Scope that this identity can access; see
[Gateway request Scope](../operate/deploy-server.md#gateway-request-scope).
