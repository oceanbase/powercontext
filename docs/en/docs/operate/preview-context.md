---
title: Preview context for a question
description: Preview the exact text, UTF-8 byte count, selected items, and omissions returned by POST /v1/context/prepare in the Dashboard.
---

# Preview context for a question

Open **Context preview** (`/dashboard/context-preview`) in the Dashboard to test what `POST /v1/context/prepare` returns for a question in the current Scope across different family selections and byte budgets.

## Usage

1. Sign in to the Dashboard and select the target Scope. Opening the page or editing inputs never calls preparation.
2. Enter a non-empty question, select any combination of **Atomic Memory (`memory`)**, **Experience (`experience`)**, **Profile (`profile`)**, and **Topic Memory (`topic-memory`)**, and set a byte budget between `512` and `32,768` bytes (default `4,096`).
   - Families are sent in fixed order with limit `1` each. Note that Atomic Memory is requested as `memory` even though receipt items report `atomic-memory`.
3. Click **Preview context** to run `POST /v1/context/prepare` once with `include_receipt=true`:
   - Submitting may run retrieval, incur model usage, and create diagnostic records. It does not generate an answer, deliver context to a session, or change defaults.
   - The returned text is displayed verbatim alongside its actual UTF-8 byte count and requested budget; **Copy exact text** reproduces the returned string verbatim.
   - When a receipt is present, selected items (source Scope, exact revision, bytes, truncation) and reported omissions are shown. When no receipt is returned, the text and copy button remain available with no assumptions about omissions.
   - Denied access and service failures are reported separately from empty responses. Empty responses explain budget omissions (such as `no_fitting_truncation` or `below_min_bytes`) or completed zero-hit searches; when the cause cannot be determined, only that no context was returned is stated.
4. Editing the question, families, or budget marks the displayed result stale; switching Scopes clears inputs and results and discards any late response.
