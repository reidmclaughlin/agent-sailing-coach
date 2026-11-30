---
description: Generate an implementation plan from an approved spec and execute it
---
1. Read the target `spec.md` in `specs/` and all rules in `.agents/rules/`.
2. Switch to Planning mode and generate an **Implementation Plan** artifact and a **Task List** artifact mapping directly to the spec's Acceptance Criteria.
3. Wait for explicit user approval on the Implementation Plan artifact before creating or editing any files in `src/`.
4. Implement tasks sequentially, verifying each tool with a dry-run test before moving to the next task.