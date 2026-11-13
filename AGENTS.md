# Project guidance

- Desktop UI: Python and PySide6; current UI/UX work targets Windows.
- Read `docs/windows-studio-design.md` before changing desktop layouts or save/apply behavior.
- Keep existing settings, profiles, memory and SQLite formats compatible.
- UI threads must not perform provider requests or SQLite reads. Workers return plain data through queues.
- Preserve reward priority, privacy checks and the separate meaning of autonomous preview/publication.
- Do not display editor drafts as the active worker configuration.
- Never emit credentials, raw chat or prompt text in structured UI events.
- Use shared theme tokens and widgets instead of isolated style sheets or new icon systems.
- Check compact layouts and both themes after layout changes.
- Tests use temporary data and mock APIs; never launch the real bot to test UI.
- Regression checks: unittest discovery, existing GUI smoke scripts, `tests/smoke_windows_studio.py`, and the Windows package smoke test.

## User-approved development workflow

These preferences were approved by the user for this project. They override conflicting Superpowers defaults; keep the installed plugin files unchanged.

- Use `superpowers:brainstorming` for new features, new subsystems and materially unclear behavior. Read the existing implementation before asking questions. Simple, clearly specified fixes and documentation/configuration changes may proceed directly, with a short explanation and suitable checks, without another design approval.
- For substantial features, agree on observable behavior and acceptance examples, then save the design and use `superpowers:writing-plans`. Review the resulting plan with the user before implementing. Approval of a concrete design or plan persists: do not ask again for steps already covered by it.
- If the desired behavior is still unknown, agree on a small exploratory prototype, record assumptions and findings, then refine the requirements. Do not claim a prototype proves production readiness.
- After plan approval, use the Sol orchestrator and Terra implementer workflow in `docs/agent-workflow.md`. Delegate suitable bounded tasks to fresh implementer subagents; use an independent reviewer for substantial changes and the combined result. At most two child agents may run concurrently. Workers and reviewers do not spawn further agents.
- The orchestrator is `gpt-6.1-sol` at `xhigh`; `implementer` is `gpt-6.1-terra` at `high`; `reviewer` is `gpt-6.1-sol` at `high`. Pass model AND reasoning effort explicitly when the tool does not support custom role selection. Use `fork_turns: "none"` when available and supply the role instructions and a focused task brief. Do not silently substitute unavailable models.
- The orchestrator owns architectural decisions, task boundaries, integration and final acceptance. Keep tightly coupled concurrency, cancellation, storage compatibility and cross-component changes with Sol rather than forcing them onto Terra.
- Use TDD for agreed deterministic behavior and bug regressions. Confirm that new tests detect the intended missing behavior or defect; do not weaken assertions to obtain green tests. Uncertain UI/interaction prototypes and subjective AI quality need suitable visual/scenario evaluation instead of obligatory test-first implementation or exact generated-text assertions. Never delete correct existing work merely because it predates a test.
- Once execution is authorized, complete routine implementation, verification and fixes without per-task permission prompts. Return to the user for material product choices or scope changes that the agreed requirements do not answer. Do not invent product requirements to satisfy a plan.
- Parallel code writers require separate, explicitly assigned worktrees and branches; a fresh subagent context alone is not filesystem isolation. Serialize dependent changes and apply them to the integration checkout before final verification. Reuse a suitable existing checkout; use the Codex worktree tools for new managed worktrees.
- Keep progress, verification evidence, decisions and remaining questions with the plan. Re-read them after compaction or handoff. Do not delete those records as automatic skill cleanup or discard unresolved correctness failures as completed work.
- Preserve existing uncommitted files. Stage only task-owned files when committing; use explicit task-base/current-head comparisons for review, including staged, unstaged and task-owned new files. Push, shared-branch merge, release and publication still require the user's authorization for that action.
