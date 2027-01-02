---
title: Install Skills in Agents
description: Register explicit local Codex or Claude Code Skill directories for discovery and managed publication.
---

# Install Skills in Agents

Register a local target before scanning external Skills or publishing an approved managed Skill programmatically.

## Inspect a revision before installing

In Dashboard, open **Experiences & Skills → Skill**, select a Skill and check the revision number. **Skill package** lists directories, relative filenames, byte counts and executable flags. You can inspect these without registering an installation target. Use **Files** in revision history to open another version. Legacy instructions may have no package.

**Download ZIP** retrieves only the displayed revision, for example `skill-r1.zip`. The Server checks the exact manifest, byte count and SHA-256 digest before sending the stored ZIP. Neither preview nor download installs or runs a file. Review any scripts before using them. If transfer or verification fails, choose **Reload** to request the same revision. For denied access, check your session and permissions.

## 1. Set the target configuration

```bash
export POWERCONTEXT_SERVER_EXTERNAL_SKILLS='{
  "host_id": "workstation-1",
  "targets": [
    {
      "target_id": "codex-project",
      "agent_kind": "codex",
      "installation_scope": "project",
      "path": "/srv/project/.agents/skills",
      "allow_managed_publish": true
    }
  ]
}'
```

Use one unique `target_id` per directory. `agent_kind` is `codex` or `claude_code`; `installation_scope` is `user`,
`project`, or `plugin`. For Claude Code, use its Skill directory, for example `/srv/project/.claude/skills`.

## 2. Restart and inspect

Restart the Server, then use the Skills Library or the external Skill commands to scan the configured scope. The Server
only scans immediate package directories under listed targets. It does not infer a home directory or install a package.

`allow_managed_publish` is `false` by default. Set it to `true` only for a target where the authenticated Server may
publish an approved managed Skill. Publication cannot select an arbitrary path or overwrite a foreign or modified
package.

For the configuration schema and compatibility form, see [Configuration](../operate/configuration.md).
