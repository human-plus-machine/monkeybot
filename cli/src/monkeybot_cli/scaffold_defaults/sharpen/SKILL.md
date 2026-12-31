---
name: sharpen
description: Push an existing request or active plan deeper (not bigger) with expert methods, raw-source grounding, and independent verification.
disable-model-invocation: true
---

# Sharpen

Take a known task, prompt, or active plan and push it **deeper, not bigger** before execution.

## Boundaries

- **Never modify source code or execute the task.** Your job is to deepen the specification and verification rigor, not implement it.
- **Active plan exception (Plan mode only):** If you are currently in `plan` mode and an active `.monkeybot/plans/<slug>.md` exists (or the user points to one), update that plan file with the sharpened rigor in addition to summarizing the upgrades in chat. Otherwise, output text in chat only.

## Procedure

1. **Ground in raw sources**
   - Read the actual files, data, schemas, or existing plan referenced by the request. Reject vague abstractions when the raw source is available to inspect.
2. **Audit across four depth lenses**
   - **Expert action**: What would a top-tier practitioner in this field naturally check, measure, enforce, or structure that the user did not ask for?
   - **Raw material**: What is the rawest authoritative source or input to start from instead of pre-digested summaries or assumptions?
   - **Methods & invariants**: What exact mechanisms, algorithms, constraints, data contracts, or tooling should be used instead of hand-waving?
   - **Independent verification**: What external oracle (automated tests, benchmarks, linters, typechecks, schema validators, reproducible fixtures, or measurable criteria — never just the agent's opinion) proves the work is right?
3. **Separate empirical choices from human decisions**
   - **Empirically settleable**: Direct execution to prototype, benchmark, or test competing technical options and choose based on evidence.
   - **Subjective / human preference**: Surface product, UX, scope, or trade-off choices explicitly for the user to decide instead of silently guessing.
4. **Deliver the sharpened output**
   - State the key depth upgrades concisely (what was too vague before and what replaces it, without adding scope creep).
   - Provide the **rewritten, sharpened prompt** demanding those exact methods, invariants, decision splits, and independent verification checks.
   - If updating an active `.monkeybot/plans/<slug>.md` in Plan mode, revise the plan file in place so every affected task, risk, and verification command reflects the sharpened rigor.
