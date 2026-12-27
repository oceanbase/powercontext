# PowerContext Documentation Style Guide

This guide defines the writing and visual structure standards for PowerContext documentation (`docs/en/docs/`, `docs/zh/docs/`) and engineering posts. It aims for **Stripe-grade** scannability, clarity, and progressive disclosure.

## 1. Information Architecture: Separate Intent with Diátaxis

Each page and section should serve **one primary reader intent** instead of mixing tutorials, API specs, and implementation history in the same paragraph:

| Document Type | Reader Goal | Typical Location | Writing Standard |
| --- | --- | --- | --- |
| **Tutorial** | Complete a first end-to-end path quickly | `get-started/quickstart.md`, `workflows/codex-workflow.md` | Linear steps, minimal prerequisites, visible expected output at each step |
| **How-to Guide** | Accomplish a specific integration or ops task | `integrations/`, `workflows/`, `operate/` | Open with audience and prerequisites, lead with commands/config, defer edge cases |
| **Reference** | Look up exact parameters, fields, enums, or errors | `develop/http-api.md`, `operate/configuration.md` | Prefer tables and structured definitions over prose paragraphs |
| **Explanation** | Understand concepts, boundaries, and trade-offs | `get-started/core-concepts.md`, `workflows/architecture.md` | Use diagrams and clear comparisons to build a mental model |

## 2. Paragraph and Scannability Discipline

Developers skim web documentation in an **F-pattern** rather than reading walls of text linearly:

- **One idea per paragraph**: Keep paragraphs short (3–4 lines; roughly ≤ 150 Chinese characters or ≤ 60 English words). Split or convert longer prose into lists or tables.
- **Inverted pyramid (BLUF)**: Lead every section with the conclusion, default behavior, or command first; follow with conditions and exceptions.
- **Break up prose walls**: Never stack more than **2–3 consecutive prose paragraphs** without a visual anchor (H3 heading, list, table, callout, or code block).
- **Progressive disclosure (80/20 rule)**: Keep the main flow focused on the 80% default path. Move legacy compatibility, rare edge cases, and low-level details into a later section or a `<details>` block.

## 3. Prefer Native Visual Components

Use native Markdown structures that render cleanly on both **Fumadocs** and **GitHub**:

| Content Pattern | Preferred Visual Form | Avoid |
| --- | --- | --- |
| **3+ parallel conditions or behaviors** | Bullet list with bold lead-ins (`- **Term**: explanation`) | Semicolon-chained prose paragraphs |
| **Parameters, env vars, enums, status codes, routes** | Markdown tables (`\| Name \| Default \| Description \|`) | Multi-hundred-word inline-code prose walls |
| **Flows, architectures, state transitions, migration chains** | Mermaid diagrams (` ```mermaid `) | Hand-drawn ASCII box art or single-line arrow blocks |
| **Notes, tips, warnings, cautions** | GFM Alerts (`> [!NOTE]`, `> [!TIP]`, `> [!WARNING]`, `> [!CAUTION]`) | Inline "Note: ..." caveats buried mid-paragraph |
| **Advanced compatibility / rare edge cases** | Collapsible `<details><summary>...</summary>` blocks | Inline digressions that break task flow |
| **Section landing navigation** | Fumadocs `<Cards>` / `<Card>` (`.mdx`) or compact routing tables | Long prose link lists |

> [!TIP]
> The website automatically renders standard GFM Alerts (`> [!NOTE]`, etc.) as native Fumadocs `<Callout>` components via `remarkGfmCallout`, and renders ` ```mermaid ` fences as theme-aware SVG diagrams via `remarkMdxMermaid`.

## 4. No Defensive CYA Disclaimers or Internal Leaks

User-facing documentation should state what the product does and how to use it:

- **Avoid CYA disclaimer chains**: Do not repeat "does not prove / does not guarantee / is not a billing ledger / does not grant execution permission" across sections. State the positive contract clearly once.
- **Keep internal engineering artifacts out of user docs**: Omit internal PR/issue numbers, milestone codes (`G5-A`, `P1/P2`), branch development history, unit-test fixture paths, and ad-hoc QA logs.
- **Skip obvious lecturing**: Remove reminders that interrupt the reader's workflow without adding actionable guidance.

## 5. Idiomatic Language and CommonMark CJK Punctuation

- **Keep CJK punctuation outside `**`**: Write `**Term**: ...` or `**Heading**。...` instead of `**Heading。**...` so CommonMark right-flanking rules render bold text reliably on both GitHub and Fumadocs.
- **Use active, direct language**: Make the user, command, or concrete component the subject of the sentence. Avoid abstract-noun subjects, literal translationese, em-dash chains, and negation-contrast crutches.
