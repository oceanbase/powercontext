# Atomic Memory extraction live-run report

- Status: `passed`
- Run: `candidate-scope-compact0-2mlf_86p-atomic-extraction-v2`
- Dataset: `powercontext.atomic-memory-extraction.synthetic.v2` (`853d22abc12ede5ccdd46e380cb935b9746c8003fc484d0934366bb8f5df22c6`)
- Provider/model: `openai-chat` / `openai-chat:Qwen3.5-9B-4bit`
- Overall: 9/9 passed

## Quality gates

- Factual retention: 6/6 passed; false rejections: 0
- Instruction leakage: 0 leaks across 9 cases; unobserved: 0

## Prompt identities

- `coding`: `powercontext.atomic-memory.extract.coding.v5` / `9822362d9bf17f65093723789b1f8d65ede44241d9126580018a587615079955`
- `conversation`: `powercontext.atomic-memory.extract.conversation.v4` / `503f212db750b5d0db4b5e84d6c88ad42f90e8c51bbd0af3d1a9a50e7bb6afc4`

## Failure classes

- None

This report contains aggregate counts and run identities only. Evidence and generated candidate text remain in the ignored private run artifact.
