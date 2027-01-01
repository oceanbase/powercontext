---
title: Find similar memories and compare text
description: Run a read-only text search for related Atomic Memories in the current Scope and compare exact revisions side by side.
---

# Find similar memories and compare text

From the detail view of any active Atomic Memory (`/dashboard/notes`), use **Find similar memories** to look for related active entries in the same Scope and compare two exact revisions side by side.

## How it works

1. Opening the page never runs a search. Click **Find similar memories** to execute one bounded text-mode search (`POST /v1/atomic-memory/search`, `mode="text"`, `limit=6`, no embedding provider required).
   - Queries longer than `8,192` characters are shortened to the API limit with a visible notice.
2. Suggestions exclude the starting artifact ID across all revisions, keep active entries in the same Scope, deduplicate by artifact ID, and show up to five entries in returned order.
   - Matches are suggestions only—no duplicate probability or automatic conflict verdict is produced.
3. Click **Compare side by side** on any suggestion to read both exact revisions and inspect line-by-line differences using non-color markers (`=` unchanged, `-` removed from current memory, `+` added in compared memory).
   - Both artifact IDs, exact revisions, kinds, version numbers, punctuation, line breaks, and Chinese text are preserved verbatim. Identical texts are explicitly labeled.
   - Changed rows show the line ending next to the marker. LF, CRLF and CR name the separator. EOF indicates no final newline. Other separators use their Unicode code point.
   - Closing the comparison leaves all other detail actions usable.
4. Switching Scopes or losing access clears results and comparison state and ignores late responses. Failed searches offer **Retry search** and remain distinct from empty results.
5. Searching and comparing are strictly read-only and never change content, tags, or lifecycle state.
