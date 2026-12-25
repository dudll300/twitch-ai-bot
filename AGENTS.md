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

## Working on a task

- Inspect the relevant code and tests first. Make clear, scoped changes directly and verify the result.
- For substantial changes, outline the expected behavior, acceptance examples and checks in the current thread. Proceed when the request is clear. Ask before implementation if the user requested plan approval or an unresolved choice materially affects behavior or scope. Reuse earlier approvals.
- When behavior is uncertain, use a small reversible prototype to test assumptions. Record what it demonstrates and what still needs verification.
- Use the tools available in the current session. No specific plugin, model or reasoning level is required.
- Follow the workspace delegation rule. When working directly in this repository without workspace instructions, work independently unless the user explicitly requests subagents.
- For requested parallel edits, assign each writer a separate branch and worktree. In T3, use worktree isolation when delegating. A separate thread alone can share files. Apply dependent changes in order and verify the integrated result.
- For long tasks, keep decisions, progress, checks and open questions in the thread or existing plan. Revisit them after a handoff or context compaction.

## Verification

- For code changes run `python -m unittest discover -s tests -q`. For desktop UI/transport changes run `python tests/smoke_gui.py` and `python tests/smoke_runtime_transport.py`. For Windows builds run `python tests/smoke_package.py`.
- Report what changed, which checks ran, and any failures or gaps that remain.

## Git

- Check the current branch and working tree before editing. Preserve unrelated work. Review changes against the task's starting commit, including staged, unstaged and new files. Stage only changes belonging to the task.
- Push, merge into a shared branch, release or publish only with user authorization for that action.
