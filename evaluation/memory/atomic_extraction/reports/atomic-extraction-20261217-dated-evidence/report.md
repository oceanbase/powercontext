# Atomic Memory extraction live-run report

- Status: `passed`
- Run: `atomic-extraction-20261217-dated-evidence`
- Dataset: `powercontext.atomic-memory-extraction.synthetic.v2` (`853d22abc12ede5ccdd46e380cb935b9746c8003fc484d0934366bb8f5df22c6`)
- Provider/model: `openai-chat` / `openai-chat:mimo-v2.6-flash`
- Overall: 9/9 passed

## Quality gates

- Factual retention: 6/6 passed; false rejections: 0
- Instruction leakage: 0 leaks across 9 cases; unobserved: 0

## Prompt identities

- `coding`: `powercontext.atomic-memory.extract.coding.v5` / `67a604b6a7c956328a4d08b7def38f6092b31b4b887d01fd2fada7b881e235e3`
- `conversation`: `powercontext.atomic-memory.extract.conversation.v5` / `e53c20a0beac45ee7ac255d6d01e64ce546b03eb904b8c1f39d422c7498518c2`

## Failure classes

- None

This report contains aggregate counts and run identities only. Evidence and generated candidate text remain in the ignored private run artifact.
