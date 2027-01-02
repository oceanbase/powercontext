---
title: Preview Skill files and download a revision
description: Inspect a Skill revision's file manifest and download its integrity-verified ZIP archive from the Dashboard.
---

# Preview Skill files and download a revision

Open any Skill revision in the Dashboard (`/dashboard/skill`) to review its package file metadata before reusing it, and download the exact revision you inspected—even after newer revisions are published.

## What is shown

- Revision number, file count, archive size, and total unpacked size.
- Relative file paths grouped by directory (including nested and Chinese paths), with file size, executable flag, and category (**Instructions**, **Reference**, **Script**, or **Other**).
- Exact-revision links from revision history (`Files · r<revision>`) so switching between revisions always targets that revision.

## Integrity-verified downloads

- Clicking **Download ZIP (revision N)** requests `/dashboard/skill-package-download` using the signed-in Dashboard session (no credentials appear in page scripts).
- The Dashboard calls both `POST /v1/skill/package/manifest` and `POST /v1/skill/package/download` for that exact `(scope, skill_id, revision)` and verifies the decoded byte count against `archive_size` and the SHA-256 digest against `archive_digest`.
- A mismatched size, digest, or invalid response blocks the download (HTTP `502`).
- Downloaded filenames include the revision (`<skill>-r<revision>.zip`).
- Instruction-only revisions remain readable and explain that there is no package to download. Denied access, unavailable revisions, and transfer errors are reported separately without showing another revision's files or producing an empty ZIP.
- Preview and download never execute or install scripts.
