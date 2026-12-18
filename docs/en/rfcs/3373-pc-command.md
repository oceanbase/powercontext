---
title: "RFC 3373: The pc Command and Local Service Management"
description: "Add a short command, pc, to start, link, update, and inspect a local PowerContext."
---

- Proposal Name: `pc_command`
- Start Date: 2026-12-18
- RFC PR: [oceanbase/powercontext#3373](https://github.com/oceanbase/powercontext/pull/3373)
- Tracking Issue: [oceanbase/powercontext#3296](https://github.com/oceanbase/powercontext/issues/3296)

# Summary

Add a short command, `pc`, to start, link, update, and inspect a local PowerContext. All existing `powercontext` commands stay.

# Motivation

Today, running memory and the Gateway locally takes these steps:

```sh
powercontext config init --output .env
powercontext service install --env-file .env
# download pc-gateway, set environment variables, run it in another terminal
powercontext setup codex
# to upgrade: stop the service, reinstall, decide on db-migrate, replace the Gateway, start again
```

These steps are spread across several commands, and the Gateway and upgrades are still done by hand.

RFC 1733 says, "Dedicated designs determine command names, platform adapters, daemon execution, and distribution formats." This RFC is that design for the command-line entry point and local service management of this project.

# Guide-level explanation

## Concepts

You only need four concepts to use `pc`:

- **Core**: the service that stores and retrieves memory, previously the local Server.
- **Gateway**: an optional OpenAI-compatible model endpoint that forwards Agent requests to the upstream API and adds context from Core when needed.
- **link**: connect an Agent to Core over MCP. If the Agent supports it, its model requests go through the Gateway too.
- **Manager**: whoever starts and stops Core (CLI, Desktop, or an external program). `pc` only changes a Core managed by the CLI.

```mermaid
flowchart LR
  PC["pc"] -.->|"Start/stop / update"| GW["Gateway"]
  PC -.->|"Start/stop / update"| Core["Core"]
  Desktop["Desktop"] -.->|"Start/stop / update"| Core
  Agent["Coding Agent"] -->|"OpenAI-compatible API"| GW
  Agent -->|"MCP"| Core
  GW -->|"Loopback TCP (UDS in containers)"| Core
  GW --> LLM["Upstream model API"]
```

Dashed lines show service management, and solid lines show runtime traffic. Each Core has only one manager.

## Naming

- Commands are named after operations: `up` / `down`, `link` / `unlink`, `update`, `status` / `dashboard`. `pc gateway` is the exception because it configures the upstream model address and key.
- A new Agent goes under `pc link <agent>`, and a new component becomes a `pc up` option. No new top-level commands.
- The command itself is the short name `pc`, while anything written into external configs or system services uses `powercontext`. Options use hyphens, such as `--base-url` and `--api-key`.

## Usage

```sh
# First run
pc gateway                                   # enter the upstream address, key, and model
pc up                                        # register Core and the Gateway as user services
pc status

# Link and unlink
pc link codex --model gpt-4o-mini            # print only
pc link codex --model gpt-4o-mini --write    # write a separate Codex profile
pc link claude-code --write                  # MCP only (same for Antigravity)
pc unlink codex

# Update and roll back
pc update --check
pc update                                    # confirm, then run
pc update --rollback <id>                    # revert to before the update, dropping data written since

# Desktop already installed
pc up                                        # only connect the Gateway to Desktop's Core
pc down                                      # stop the Gateway only, or Desktop's Core too with --all
```

## Relationship to powercontext

Daily operations move to `pc`:

```text
powercontext service install / stop / status          ->  pc up / down / status
powercontext config init                              ->  pc gateway   # upstream model settings
powercontext setup codex / claude-code / antigravity  ->  pc link      # standard integration
manual upgrade                                        ->  pc update
```

Running `setup` for these three Agents prints a one-line hint recommending `pc link`. Users who need plugins or hooks keep using `setup`.

`server` (including `db-migrate`), `service`, `doctor`, `setup` for the other 9 Agents, and the content and operations commands stay in `powercontext`.

# Reference-level explanation

## Local Services and RFC 3003

`pc up` registers the Gateway as a separate user service connected to Core over loopback TCP. Core keeps its service registration from RFC 1299.

RFC 3003 proposes registering the two together over UDS. But the Gateway is optional locally, and combining them would make Core unreachable whenever the Gateway stops. Local deployments therefore follow this RFC, while container deployments keep the combined form from RFC 2199.

## Configuration Files and Link Records

```text
~/.config/powercontext/
├── core.env        # Core settings
├── gateway.env     # Gateway settings
├── revisions/      # each change is written to a new file and swapped in, old files stay here
└── links.json      # records written by pc link --write
```

In the env files, `pc` only changes lines inside its managed block. Without a terminal, `pc gateway` takes everything from arguments and reads the key from stdin.

`pc unlink` only removes items that are recorded in `links.json` and still unchanged.

## Upgrades and Database Migration

`pc update` calls `powercontext service` and `powercontext server db-migrate`:

```text
stop services -> read-only plan with the new version -> swap in new programs -> migrate -> start new services
```

For now, whether a migration is needed is only known once the services stop and the new version runs `plan`. If a migration is needed and the user declines, the old services restart and the update ends there. A failure before the migration starts restores the old programs and restarts the old services. A failure after it starts leaves things as they are (same as RFC 1771), and the user picks `--resume` or `--rollback`.

Automatic upgrades cover macOS and Linux installs made with `uv tool` using SQLite or embedded seekdb. For OceanBase, `pc update` prints DBA steps. For other install methods, it prints the upgrade command.

# Drawbacks

- `pc` and `powercontext` live side by side, and `pc` may clash with an existing command of the same name.
- Not supported yet: the Gateway service and `pc update` on native Windows, and a Desktop-managed Core with authentication enabled.

# Rationale and alternatives

- **Standalone command**: `powercontext` already has more than 20 top-level commands and can be extended by plugins.
- **`pc gateway`, not `pc model`**: avoids confusion with Core's Embedding and Rerank models.
- **`pc link` prints by default**: the user sees the changes before any external Agent config is touched.

# Prior art

The `up` / `down` commands of Tailscale and Docker Compose. Related designs in this repository: RFC 1299, 1733, 2199, and 3003.

# Unresolved questions

1. If [Issue #3281](https://github.com/oceanbase/powercontext/issues/3281) removes the built-in backup from `db-migrate`, who provides the SQLite rollback point for `pc update`?
2. How should existing users' custom `.env` files and `~/.config/powercontext/` be unified later?
3. When does the `setup` hint become a deprecation warning, and when is it removed?

# Future possibilities

- More Agents for `pc link`, and an uninstall command.
- Desktop showing `pc link` records read-only.
- A published Gateway image.
