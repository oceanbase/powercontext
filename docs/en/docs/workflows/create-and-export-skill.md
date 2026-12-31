---
title: Create and export a Skill
description: Generate a managed Skill Candidate from exact evidence, approve it, and export one Revision to Codex.
---

# Create and export a Skill

Generate a managed Skill when reviewed evidence can support reusable instructions and validation checks. Approval
creates an immutable Skill Revision. A separate export makes one exact Revision available to Codex.

## Before you begin

Start the Server with a generation model and confirm that managed Skill generation is enabled:

```bash
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
```

In another terminal:

```bash
powercontext capabilities
```

The output should report `Managed Skill generation: enabled`. Set `POWERCONTEXT_SCOPE_ID` to an existing ID returned
by `create_scope`, then choose one provenance origin before generating:

| Origin | Use it when |
| --- | --- |
| `experience` | One or more approved Experience Revisions support a new Skill |
| `source` | Exact official or human-authored Sources directly support a new Skill |
| `usage` | Usage Sources support an update to an exact existing Skill Revision |

## 1. Generate a Candidate

From an approved Experience:

```bash
powercontext skill generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --origin experience \
  --artifact-ref experience/EXPERIENCE_ID@REVISION \
  --reason "Turn the reviewed lesson into reusable instructions."
```

From exact Sources instead:

```bash
powercontext skill generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --origin source \
  --source-ref content/SOURCE_ID \
  --reason "Create a Skill from the approved operating procedure."
```

Generation can return `pending`, `no_op`, or `approved`. When automatic approval is enabled for the Scope, a new Skill derived from approved Experience can proceed directly to export.

## 2. Review and approve the Candidate

Inspect the returned Candidate:

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

Check its name, discovery description, complete instructions, validation checks, and exact lineage. Then approve the
version you inspected:

```bash
powercontext candidate approve \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  CANDIDATE_ID
```

The response should have `status: approved` and an exact Skill `result_artifact`. Approval does not install the Skill
or grant execution authority. To revise or reject the proposal, follow [Review Candidates](review-candidates.md).

## 3. Read the exact Skill Revision

Use the Artifact ID and Revision from `result_artifact`:

```bash
powercontext skill show \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --revision 1 \
  SKILL_ID
```

The response contains the approved content and its exact Source and Artifact lineage. Managed Skills do not enter
`PreparedContext`; they remain available through exact reads and explicit export.

### Inspect and download a package in the Dashboard

Sign in to the Dashboard, select the Scope, and open **Experiences & Skills** → **Skill**. Open a Skill to see
**Package files**. For an earlier revision, expand **Revisions and changes** and choose **View files** on its row.
Check the revision number, file count, ZIP size and unpacked size. The list groups files by directory and shows
each file's size and executable flag. It identifies `SKILL.md`, `references/` and `scripts/` separately.

Choose **Download ZIP** to save the stored archive for the displayed revision. For example, if revision 2 added
`scripts/检查/verify.sh`, downloading revision 1 as `release-preflight-r1.zip` leaves that script out. Previewing the
manifest and downloading the ZIP never install or run files. An instruction-only revision remains readable and
has no ZIP.

The Dashboard checks the decoded byte count and SHA-256 digest against the manifest's `archive_size` and
`archive_digest`. If verification or transfer fails, no file is saved. Choose **Reload** to read the same revision
again. If you lose access, sign in again or ask for read access. If a revision is unavailable, select another
one explicitly.

## 4. Export the Revision to Codex

For Codex export, the Skill name must contain at most 64 lowercase letters, digits, and single hyphens. Its description
must contain at most 1,024 characters and no angle brackets. The destination directory name must match the Skill
`name`. For a repository-local Codex Skill:

```bash
powercontext skill export \
  --target codex \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --revision 1 \
  --destination .agents/skills/backend-validation \
  SKILL_ID
```

The command creates a new directory containing:

```text
.agents/skills/backend-validation/
├── SKILL.md
└── powercontext.json
```

`powercontext.json` records the exact Artifact reference and rendered-content hash. The command refuses to replace an
existing destination. The managed Skill Revision remains authoritative; the directory is a host-local projection.

Codex detects the exported repository-local Skill automatically. If it does not appear, restart Codex.

## Evolve a Skill from usage

Use the `usage` origin with the exact current Skill Revision and Sources that record how it performed:

```bash
powercontext skill generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --origin usage \
  --target skill/SKILL_ID@REVISION \
  --source-ref content/USAGE_SOURCE_ID \
  --reason "Update the validation steps from observed usage."
```

The CLI adds the target to Artifact evidence. Review and approve the replacement Candidate before exporting its new
Revision. If an export destination already exists, inspect and handle that projection explicitly before exporting
again; the command never overwrites it.

For external Agent-native Skill discovery and import contracts, see [Interfaces](../develop/interfaces.md).
