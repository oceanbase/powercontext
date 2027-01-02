# Sanitized local Server demo fixtures

These JSONL fixtures were recorded from a local PowerContext Server running against a disposable SQLite database
using synthetic memories and `POST /v1/context/prepare` with `"include_receipt": true`.

- `server-demo-window1.jsonl`: four measured requests covering a repeated question (two distinct receipts), a second
  memory topic, and a valid empty selection (`selected: []`).
- `server-demo-window2.jsonl`: three measured requests after revising one Atomic Memory from revision `1` to revision
  `2` with shorter text and adding one new Atomic Memory, plus a valid empty selection (`selected: []`).

Before committing, all Server-generated Scope IDs, Artifact IDs, and Receipt IDs were replaced with synthetic fixture
aliases (`fixture-scope-1`, `fixture-mem-*`, `fixture-rcpt-*`), and all query text, memory bodies, prepared content,
and digests were excluded.
