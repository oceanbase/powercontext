---
title: "RFC 0000: Stable device identity"
description: "A hardware-derived device id pinned once per computer, distinct from hostname and server installation id."
---

- Proposal Name: `stable_device_identity`
- Start Date: 2026-12-15
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)

# Summary

One person may run PowerContext on several computers. The hostname is a label, and `server_id` identifies one database, so neither value stays put when the computer is renamed or the server is reinstalled. This RFC adds a device id: a lowercase UUID written once to a pin file, taken from the platform hardware id, and never rewritten by PowerContext. A local command prints it. Operators and agents can use that id as a Scope binding and as a per-machine export path.

# Motivation

A Scope can mean "shared by the agents on this computer" without meaning "shared by every computer." Exporting that Scope into a tree keyed by hostname breaks in both directions: renaming the computer forks the directory, and two reinstalls that reuse a hostname collide. Replacing the PowerContext data directory issues a new `server_id` for the same hardware, so installation identity is also the wrong key.

Agents that archive per-machine material need an id that is:

- different on each of the operator's computers
- unchanged by reboot, rename, and server reinstall
- not rotated by the product or by an agent prompt

A firmware or platform UUID is the right first value. It is not perfect: a cloned disk can duplicate it. After the first pin, the pin file is the source of truth, including when a later hardware lookup would return something else.

# Guide-level explanation

A device id names one computer. It is not a Scope, not a user, and not a server installation.

The pin file is `~/.powercontext/device-id`. It holds one UUID and a trailing newline. PowerContext creates it only when asked, and only when the file is absent. The mode is `0444`. Later reads do not open it for writing.

```bash
powercontext device-id          # print the pin, or exit 2 when it is absent
powercontext device-id --pin    # create the pin once, or print the pin that already exists
```

There is no rotate flag. Replacing an id is manual recovery: remove the pin file, run `--pin`, then rebind any Scope that still cites the old id. The command does not perform those steps as one action.

The first pin reads a platform id and stores the lowercase form:

| Platform | Source |
| --- | --- |
| macOS | `IOPlatformUUID` |
| Linux | DMI `product_uuid` when it is a UUID and is not nil; otherwise `/etc/machine-id` with hyphens inserted |
| Windows | SMBIOS UUID |

If that lookup fails, `--pin` exits with an error and leaves no file. The operator may write one UUID into the pin file. After a valid pin exists, `--pin` prints the canonical lowercase id and does not change the file, even when the hardware lookup would now differ.

A nil UUID (`00000000-0000-0000-0000-000000000000`) is not a valid pin and is not an acceptable derivation result.

Two computers pin once:

```text
laptop:      4b9c2e10-7a11-4d5e-9c01-6a0b2f3c4d5e
workstation: a17c6d20-5e44-4b18-9f02-0c11d22e33f4
```

Agents take `powercontext device-id` as this computer's id. They do not substitute the hostname, an editor installation id, or `server_id`.

Operators who archive per-machine exports outside PowerContext use one directory per device id:

```text
devices/<device-id>/
```

That computer is the only writer of its directory. PowerContext does not clone, pull, or push the tree. The layout keeps exports from overwriting each other. It is not a storage backend.

A machine-local shared Scope can be bound and then left alone:

```text
integration: host
kind: device
external_id: <device id>
```

This RFC does not create that binding on startup. Existing default Scopes stay as they are. The binding uses the existing Scope binding key.

# Reference-level explanation

## Identity compared with existing records

| Record | Meaning | Remains the same while |
| --- | --- | --- |
| device id | the computer | the pin file remains |
| `server_id` | one PowerContext database | that database remains |
| hostname | a display label | the computer is not renamed |
| external-skill `host_id` | a configured registry string | that configuration remains |

`device-id` does not replace `server_id` and does not change external-skill enrollment. An operator may set a skill `host_id` to the device id. This RFC does not overwrite a `host_id` that is already set.

## Command contract

`powercontext device-id` reads the pin. It does not contact the server and it does not create the file.

- Exit 0 and print the canonical lowercase UUID when the file contains one UUID.
- Exit 2 when the file is absent.
- Exit 1 when the file exists but is not a single UUID, including when the only value is the nil UUID.

`powercontext device-id --pin`:

- Absent file: derive an id, write the lowercase UUID with mode `0444` by exclusive create, print it, and exit 0.
- Present valid UUID: print the canonical form, do not rewrite the bytes, and exit 0, even if derivation would now differ.
- Present invalid contents: exit 1 and do not rewrite.
- Derivation failure while the file is absent: exit 1 and do not leave a partial file.
- Two `--pin` processes at once: one creates the file; the other reads that file and prints it.

The canonical form is lowercase hexadecimal with hyphens, `8-4-4-4-12`. The command accepts either case on read. It does not rewrite case, and it does not require a version nibble. Platform ids are not all RFC 4122 version 4.

The command is local. It works while the server is stopped. Standard output is only the id. The first time `--pin` creates the file, it may print the derivation source on standard error.

## Derivation

macOS reads `IOPlatformUUID` from `IOPlatformExpertDevice`.

Linux reads `/sys/class/dmi/id/product_uuid`. That value is used when it is a UUID and is not nil. Otherwise, if `/etc/machine-id` is 32 hexadecimal characters, hyphens are inserted to form a UUID. `machine-id` can change when the OS is reinstalled. After the pin exists, that change is ignored.

Windows reads the SMBIOS UUID. The pin contract does not depend on whether the implementation calls a Win32 API or a documented system command.

On an unsupported platform, `--pin` exits 1 when the file is absent and tells the operator they may write the pin file once.

## What does not change

- Scope ids, memory revisions, and `server_id` stay as they are.
- No migration runs.
- No network call is added.
- No git remote is added.
- Startup does not create a Scope or a binding.

## Export convention

This convention binds operators and agents. It does not bind the server:

- The path key is the canonical device id.
- A computer writes only `devices/<its device id>/`.
- Other device directories are not modified from that computer.
- Secrets, environment files, database files, and tokens are not export content.
- Renaming a device directory is not a supported operation. The name is the id.

# Drawbacks

The pin lives in the home directory, so copying that directory or cloning the disk copies the id. PowerContext will not try to detect a clone. A silent new id would split history. Treating a restored machine as the same device is the safer default.

Hardware ids are missing or nil on some virtual machines. Those machines fall back to `machine-id`, or to a pin written by hand. That fallback is weaker than a firmware UUID. The pin file stores only the UUID, not the source, so there is one format to read.

Mode `0444` does not stop the file owner from changing permissions and editing the file. The guarantee is that PowerContext and this command do not rewrite it.

# Rationale and alternatives

- Hostname was rejected because it is a label.
- `server_id` was rejected because reinstalling PowerContext replaces it while the computer stays.
- An editor installation id was rejected because reinstalling the editor replaces it, and PowerContext would then depend on one client.
- A random UUID with no hardware input is stable after the pin, but it cannot be derived again if the pin is lost and the computer is unchanged. Hardware derivation is how `--pin` can recreate the same id after the file is removed, when the platform id did not change. That recovery is not permission to rewrite a pin that already exists.
- Storing the pin inside the PowerContext data directory was rejected because replacing that directory should not mint a new device.
- Creating a Scope binding at startup was rejected. It would choose a Scope for the operator. Binding remains an explicit write through the existing Scope binding API.
- A git backend inside the server was rejected. The directory layout does not need a new storage engine.

# Prior art

`server_id` already distinguishes installations. External skill registration already stores a caller-supplied `host_id`. That value is configuration, not a hardware pin, and this RFC does not change its schema.

Scope bindings already name an external identity as `integration`, `kind`, and `external_id`. Using `host` / `device` / `<device id>` is a use of that key, not a new binding type.

systemd `machine-id` and SMBIOS UUIDs are the usual stable machine identifiers on Linux and Windows. macOS exposes `IOPlatformUUID` for the same role.

# Unresolved questions

- A later change may record the derivation source beside the pin. This RFC keeps a single UUID so readers do not parse a second format.
- The Windows implementation may call a Win32 API or a system command. The pin contract is the same either way.
- Detecting cloned disks is out of scope.
- No other command implies `--pin`. Only the explicit flag creates the file.

# Future possibilities

- A documented example that binds `host` / `device` / `<device id>` to an existing machine-shared Scope.
- An optional policy that copies the device id into an external-skill `host_id` only when that field is empty.
- This RFC does not add a git remote to PowerContext.
