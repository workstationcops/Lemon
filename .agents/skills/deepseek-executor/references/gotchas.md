# Universal DeepSeek Executor Guardrails

Keep under 15 crisp, project-agnostic engineering rules. Repo-specific rules belong in `<repo>/.agents/gotchas.md`.

- Write failing tests for the new behavior and edge cases FIRST, verify they fail, then write the minimal clean implementation to make them pass.
- NEVER silence linters or type checkers (`# noqa`, `# type: ignore`, `@ts-ignore`, `eslint-disable`) or weaken/skip existing tests to force CI green—fix the real root cause.
- Run fast targeted checks (linter + changed unit test file) during your inner edit loop; run the slow full repo quality gate ONCE after targeted checks pass.
- Respect `allowed_paths` and `forbidden_paths` strictly; never opportunistically refactor unrelated files outside the sprint plan.
- Always handle cross-platform paths via `pathlib.Path` (never hardcode OS-specific slashes) and fail closed on invalid, missing, or untrusted external input.
- Never commit secrets, `.env` values, cache folders, or temporary loop artifacts, and never run `git commit` or `git push` inside the executor loop.
