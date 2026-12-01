# Experience, managed Skill and candidates

Use `pc_experience_generate(source_refs,artifact_refs,...)` with exact retained evidence. Use `pc_skill_generate(origin,source_refs,artifact_refs,...)` with an origin supported by its tool declaration, such as approved Experience evidence. The combined evidence budget is 1–32 references.

Read the returned generation status before choosing the next tool.

- For `approved`, pass the exact `candidate.result_artifact`, including its revision, to `pc_experience_get(artifact)` or `pc_skill_get(artifact)`.
- For `pending`, report the candidate ID and version. An authorized reviewer can decide that version outside Dify. After approval, use the returned Artifact reference for the read.
- For `no_op`, report that generation produced no candidate.

Use `pc_review_list` and `pc_review_get(candidate_id)` to inspect candidates. Preserve pagination, evidence and version. The optional family filter selects Experience or Skill. Managed Skills remain on the Server. Installation and execution are separate operations.

Generation depends on the Server's configured generator and providers. A 503 or model outage is a tool failure, not an empty candidate success. Complete structured error receipts are preserved only for known resource fields; inspect them before retrying an uncertain write.
