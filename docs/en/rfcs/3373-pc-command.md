---
title: "RFC 3373: The pc Command and Local Service Management"
description: "Add a short command, pc, to start, link, update, and inspect a local PowerContext."
---

- Proposal Name: `pc_command`
- Start Date: 2026-12-18
- RFC PR: [oceanbase/powercontext#3373](https://github.com/oceanbase/powercontext/pull/3373)
- Tracking Issue: [oceanbase/powercontext#3296](https://github.com/oceanbase/powercontext/issues/3296)

# Summary

Add a short command, `pc`, to start, link, update, and inspect PowerContext on this machine. Existing `powercontext` commands keep working during the transition.

`pc` covers one machine: a native Core and Gateway running as the current user's services. Containers follow RFC 2199, a remote Core is reached with `powercontext --server-url`, and several machines or system-wide services are out of scope. `pc status` and `pc link` read the local service registration and take no URL.

# Motivation

Today, running memory and the Gateway locally takes these steps:

```sh
powercontext config init --output .env
powercontext service install --env-file .env
# download pc-gateway, set environment variables, run it in another terminal
powercontext setup codex
# to upgrade: stop the service, reinstall, decide on db-migrate, replace the Gateway, start again
```

These steps are spread across several commands, and the Gateway and upgrades are still done by hand. RFC 1733 says, "Dedicated designs determine command names, platform adapters, daemon execution, and distribution formats." This RFC is that design for the command-line entry point and local service management of this project.

# Guide-level explanation

## Concepts

You only need four concepts to use `pc`:

- **Core**: the service that stores and retrieves memory, previously the local Server.
- **Gateway**: an optional OpenAI-compatible model endpoint that forwards Agent requests to the upstream API and adds context from Core when needed.
- **link**: connect an Agent to PowerContext. A link has an MCP part, which gives the Agent memory tools from Core, and an optional Gateway part, which sends its model requests through the Gateway.
- **Manager**: who runs Core on this machine. The Core service registration tells the CLI and Desktop apart. With no registration, a Core answering on `127.0.0.1:8000` is external. Whether the Desktop app is installed or running does not matter.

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

Dashed lines show service management, and solid lines show runtime traffic. Each Core has only one manager, and `pc` never starts, stops, updates, or configures a Core it does not manage. With Desktop or an external manager, `pc up` only connects the Gateway to that Core, `pc down` only stops the Gateway, and `--share-with-core` is refused. `pc open` opens Desktop when Desktop is the manager, and the web Dashboard otherwise. `pc status` and `pc link` work under any manager.

## Naming

- Commands are named after operations. `up` / `down` and `link` / `unlink` come in pairs, while `configure`, `update`, `status`, and `open` stand alone.
- `pc configure` saves which model API to call, and `pc up` decides what runs and where it listens.
- A new Agent goes under `pc link <agent>`, and a new component becomes a `pc up` option. No new top-level commands.
- The command itself is the short name `pc`, while anything written into external configs or system services uses `powercontext`. Options use hyphens, such as `--base-url` and `--api-key`.

## Usage

```sh
# First run
pc configure                                 # enter the model API address, key, and default model
pc up                                        # start Core and the Gateway as user services
pc status

# Link and unlink
pc link codex --check                        # preview only
pc link codex                                # write MCP only
pc link codex --gateway                      # write MCP, plus a Codex profile that uses the Gateway
pc link claude-code
pc unlink codex

# Update and roll back
pc update --check
pc update                                    # confirm, then run
pc update --rollback <id>                    # revert to before the update, dropping data written since
```

## Relationship to powercontext

`powercontext` runs and operates a Core, and `pc` sets up one machine. Upgrades move to `pc update`, and four local commands move to `pc` and then leave `powercontext`:

- `service` is replaced by `pc up`, `pc down`, and `pc status` once `pc update` no longer calls it, `pc down --uninstall` is implemented, and question 2 below is answered.
- `setup` is replaced by `pc link` once `pc link` covers every Agent `setup` supports, including their plugins and hooks.
- `config agent` is replaced by `pc link` once `pc link` can point at a remote Core.
- `doctor` is replaced by `pc status` once `pc status` checks plugins and the released plugins name `pc status` in their hints.

Each command leaves in three steps. It prints a one-line hint once `pc` covers the common case, as `setup` already does for Codex, Claude Code, and Antigravity. It warns on every run and leaves `--help` once its condition is met. It is removed one minor release later. Desktop calls the same code directly, so only the commands go, not the code.

`server` (including `db-migrate`), `config init` / `show` / `validate`, `observability`, `archive`, `code`, `source-agent`, and the content commands stay in `powercontext`, since they are needed wherever a Core runs, including containers and remote hosts. `config init` writes a full Server env, including Embedding and Rerank, while `pc configure` only sets the model API. After these steps, setting up Core, the Gateway, and Agents on one machine is done with `pc` alone.

# Reference-level explanation

## Local Services

`pc up` starts Core and the Gateway as user services (launchd on macOS, systemd on Linux). The first run registers them and says so. They keep running after the terminal closes and come back after a new login. This follows `tailscale up` rather than a foreground `docker compose up`: Agents connect at any time, and a process tied to one terminal would drop them. `powercontext server run` still runs Core in the foreground.

`pc down` stops what `pc up` started and keeps it stopped after a new login. Service files and settings stay, so the next `pc up` brings back the same setup. `pc down --uninstall` removes the launchd or systemd service registrations and keeps configuration and data, so the next `pc up` registers them again.

The Gateway is a separate service that reaches Core over loopback TCP. It listens on loopback by default. `pc up --gateway-listen` can set another address, and the Gateway then requires an access key. Core keeps its service registration from RFC 1299.

RFC 3003 proposes registering the two together over UDS. But the Gateway is optional locally, and combining them would make Core unreachable whenever the Gateway stops. Local deployments therefore follow this RFC, while container deployments keep the combined form from RFC 2199.

## Links

`pc link <agent>` writes the parts the Agent supports, then prints which files changed and how to undo them with `pc unlink <agent>`. `--check` prints the planned changes without touching disk. Without an Agent, `pc link` only lists the Agents it detects. Codex uses its Gateway part only when started with `--profile powercontext-gateway`, which `pc link` prints. `--gateway` adds the Gateway part on top of MCP, using the default model from `pc configure` unless `--model` names another. Passing `--gateway` or `--model` for an Agent without a Gateway part is an error:

```text
Agent         MCP   Gateway
codex         yes   yes
claude-code   yes   no, the Gateway does not serve the Anthropic Messages API
antigravity   yes   no
```

`pc status` lists each recorded link, the parts it uses, and whether its files still match `links.json` and its recorded Core address is still current. The check is read-only: it compares file hashes and the recorded Core address, and runs no Agent CLI. `pc unlink` removes items that still match. Items the user has changed stay on disk, are named in the output, and are dropped from `links.json`.

## Configuration

```text
~/.config/powercontext/
├── core.env, gateway.env   # read once, before pc first changes anything
├── revisions/              # the files services run from, plus the last 3
├── state.json              # points at the active revisions
└── links.json              # records written by pc link
```

Services pin the file they run from and refuse to start if it changes. So `pc` never edits a file in place: each change becomes a new file under `revisions/`, and `state.json` switches to it. After that, edits to `core.env` or `gateway.env` are ignored, and editing a file under `revisions/` makes the next start fail. `pc status` and `pc up` warn about such an edit.

Each name has one value per file. `pc` sets or removes a fixed list of names, such as the model API settings and the Gateway address, in a marked block. If one of them already appears elsewhere in the file, `pc` replaces that line in place and says so. Other lines stay as they are. Shell variables do not reach the services.

Changes apply at the next `pc up`. `pc configure --restart`, or answering yes when it asks in a terminal, applies a Core change at once. The model API reaches Core only with `pc configure --share-with-core`, which sets Core's three Generation settings and leaves Embedding and Rerank alone. Once Core keeps the Generation model and address in the parameter table proposed in [PR #3366](https://github.com/oceanbase/powercontext/pull/3366), `--share-with-core` only writes the key and the values Core first starts with, and later model changes go through Core's config API. Without a terminal, `pc configure` takes everything from arguments and reads the key from stdin.

These files hold the model API key and the Gateway access key, so `pc` keeps them private without relying on the umask. The directory is created as `0700`, and every file `pc` writes is `0600` from the start. On Windows both are limited to the current user by ACL. `pc` refuses to read a `core.env` or `gateway.env` that other users can read.

When `pc configure` or `pc up` changes or removes one of those keys, `pc` deletes every revision that holds the old value once no service runs from it, which is at once or at the next `pc up`. It also deletes the copies kept in `pc update` snapshots, and a later rollback keeps the current keys. `pc` does not edit `core.env` or `gateway.env`, and names them if they still hold the old key. Deleting a file does not wipe the disk, so a leaked key must still be revoked with the provider.

## Upgrades and Database Migration

`pc update` calls `powercontext service` and `powercontext server db-migrate`:

```text
stop services -> read-only plan with the new version -> swap in new programs -> migrate -> start new services
```

For now, whether a migration is needed is only known once the services stop and the new version runs `plan`. If a migration is needed and the user declines, the old services restart and the update ends there. A failure before the migration starts restores the old programs and restarts the old services. A failure after it starts leaves things as they are (same as RFC 1771), and the user picks `--resume` or `--rollback`.

Automatic upgrades cover macOS and Linux installs made with `uv tool` using SQLite or embedded seekdb. For OceanBase, `pc update` prints DBA steps. For other install methods, it prints the upgrade command.

# Drawbacks

- `pc` and `powercontext` live side by side, and `pc` may clash with an existing command of the same name.
- Not supported yet: the Gateway service and `pc update` on native Windows, a Desktop-managed Core with authentication enabled, and `pc update` when Core has another manager, which also keeps the Gateway on its current version.

# Rationale and alternatives

- **Standalone command**: `powercontext` already has more than 20 top-level commands and can be extended by plugins.
- **`pc configure`, not `pc gateway`, `pc config`, or `pc model`**: like `aws configure`, it saves only credentials and defaults, which are the model API address, key, default model, and whether Core's Generation shares them. Other non-secret runtime settings belong to a future Core config API. `gateway` reads as managing the Gateway process, `config` as a general settings tool next to `powercontext config`, and `model` as covering Core's Embedding and Rerank too.
- **`pc open`, not `pc dashboard`**: it opens Desktop or the web Dashboard, depending on the manager, and `dashboard` names only the second.
- **`pc link` writes by default**: it matches `powercontext setup` and the other `pc` commands, so a user who follows the `setup` hint is not left with nothing written. `--check` previews, `links.json` records every write, and `pc unlink` removes only items that still match.

# Prior art

The `up` / `down` commands of Tailscale and Docker Compose, and `aws configure`. Related designs in this repository: RFC 1299, 1733, 2199, and 3003.

# Unresolved questions

1. If [Issue #3281](https://github.com/oceanbase/powercontext/issues/3281) removes the built-in backup from `db-migrate`, who provides the SQLite rollback point for `pc update`?
2. Once `pc` manages Core, how are the Core settings it does not set, such as Embedding or an existing user's own `.env`, changed before Core has a config API?

# Future possibilities

- Pointing `pc link` and `pc status` at a remote Core.
- Desktop showing `pc link` records read-only.
- A published Gateway image.
