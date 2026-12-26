# PowerContext for Alma

[English setup](../../docs/en/docs/integrations/alma.md) · [中文接入指南](../../docs/zh/docs/integrations/alma.md) · [Issue #3484](https://github.com/oceanbase/powercontext/issues/3484)

Run `make alma-build` from the PowerContext checkout. Install `integrations/alma/dist/powercontext`
as a local Alma plugin. The build uses the pinned DSH build tools and bundles the HTTP client,
transport rules, privacy filters and prepared-context validator into a standalone ES module.
Install the [portable Agent Plugin](../agent-plugin/powercontext) separately for explicit MCP tools and Skills.

## Verification

`make alma-test` builds and type-checks the plugin, runs Node tests against its public entry point
and exercises the installed package with simulated Alma events against a real authenticated Server.
The native host test is opt-in. Build [Alma 0.4.3030](https://github.com/yetone/alma/tree/0d4ad748c44a5695ee0eccaacd1d9760d25e700b)
with Node 22 and pnpm 10.14.0 in a separate checkout.

```bash
# In the Alma checkout
pnpm install --frozen-lockfile
pnpm build:server

# In the PowerContext checkout
POWERCONTEXT_ALMA_SOURCE=/absolute/path/to/alma ALMA_NODE=/absolute/path/to/node make alma-test
```

Use the Node executable that built Alma's native modules. The host scenario launches `bin/server.mjs`
with temporary data, a loopback PowerContext Server and a local Chat Completions fixture. It checks
local plugin installation, Skill and MCP discovery, thread and project bindings, evidence on the actual
WebSocket turn's model request, Source readback and incognito handling. Repeating the same test against
[Alma PR #7](https://github.com/yetone/alma/tree/f504448f82a72d4791a2712fe307751198e27d73) exercises
the native backend with plugin hooks enabled and checks single injection and prompt capture.
Desktop UI, mobile clients, external harnesses and live model providers require separate verification.
