---
trigger: always_on
description: CampusPrint development, efficiency, and GitHub workflow rules for Antigravity.
---

# CampusPrint Workspace Rules

## Project Continuity

- CampusPrint is a local-first Flask and SQLite campus print ordering application (`app.py`, `templates/`, `static/`, `tests/test_app.py`, with local runtime data in `instance/`).
- Prompts 0–7 were completed previously using Codex and are already committed on `main`. Continue development from Prompt 8 onward.
- Preserve all existing features implemented using Codex, existing architecture, user changes, and database records/application data.

## Mandatory Development Rules

- Inspect only task-relevant files using targeted searches; do not scan the entire repository.
- Check whether requested functionality already exists before implementing it. Skip working features and avoid duplicate implementations.
- Make minimal, maintainable changes and reuse existing components, routes, templates, utilities, and dependencies.
- Avoid unnecessary or unrelated refactoring, paid APIs, and unnecessary frameworks.
- Use backward-compatible database migrations.
- Maintain authorization, validation, accessibility, and responsive design.
- Run focused regression tests after every implementation and fix relevant failures before committing.
- Never use real customer documents or payment credentials for tests.

## Efficiency Rules

- Keep planning, reasoning summaries, and execution reports concise.
- Avoid generating redundant documentation.
- Do not reinstall working dependencies unless required.
- Do not run the full test suite for trivial changes.
- Avoid repeated browser verification unless required.
- Diagnose errors before retrying failed commands; do not repeatedly attempt blocked operations.

## Mandatory GitHub Workflow

After every successful implementation:

1. Run `git status --short` and review task-related diffs.
2. Verify that no credentials/secrets, `.env` files, local databases, uploaded PDFs, caches, or virtual environments are staged.
3. Stage all safe, task-related changes, including tests and migrations.
4. Create a descriptive conventional Git commit (using the requested commit message when provided).
5. Push to the existing configured GitHub repository (`origin`, `https://github.com/KrutarthNaik/CampusPrint.git`) and current branch (`main`).
6. Verify that the remote branch contains the new commit.

Never force push, hard reset, discard or overwrite existing user changes, bypass security checks, or create unnecessary repositories or branches. If GitHub authentication, network access, or permissions prevent pushing, preserve the local commit and report the exact blocker.
