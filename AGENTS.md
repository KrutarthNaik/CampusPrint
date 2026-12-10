# CampusPrint Development Rules

## Development

- Inspect only task-relevant files using targeted searches; do not repeatedly scan the entire repository.
- Check whether requested functionality already exists before implementing it. Skip working features and avoid duplicate implementations.
- Make minimal, maintainable changes and reuse existing routes, templates, utilities, and dependencies.
- Avoid unrelated refactoring, paid APIs, and unnecessary frameworks.
- Use backward-compatible database migrations.
- Preserve existing user changes and application data.
- Maintain authorization, validation, accessibility, and responsive design.
- Run focused tests after every implementation.
- Never use real customer documents or payment credentials for tests.

## Efficiency

- Keep plans and execution summaries concise.
- Avoid generating redundant documentation.
- Do not reinstall dependencies unless required.
- Do not run the full test suite for trivial changes.
- Diagnose failures before retrying commands; do not repeatedly attempt blocked operations.

## Mandatory Git Workflow After Every Task

1. Inspect `git status` and task-related diffs.
2. Verify that secrets, `.env` files, databases, uploaded PDFs, virtual environments, and caches are excluded.
3. Stage all safe, task-related changes, including tests and migrations.
4. Commit using the requested conventional commit message.
5. Push to the configured GitHub repository and current branch.
6. Verify that the remote branch contains the new commit.

Never force push, hard reset, discard user changes, or bypass security checks. If tests fail, fix relevant failures before committing. If pushing is blocked by authentication, permissions, or network access, preserve the local commit and report the exact blocker.
