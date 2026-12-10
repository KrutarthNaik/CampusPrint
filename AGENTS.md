# CampusPrint Development Rules

For all CampusPrint tasks, follow these rules:

- Inspect only files relevant to the current task. Do not repeatedly analyze the entire repository.
- Reuse existing functions, routes, templates, and components.
- Implement only explicitly requested features.
- Avoid unnecessary dependencies, paid APIs, and architectural changes. Do not rewrite working code.
- Use safe, backward-compatible database migrations.
- Maintain responsive UI, accessibility, security, and data integrity.
- Run focused tests for modified functionality.
- Do not generate unnecessary documentation or lengthy explanations.
- Avoid repeatedly attempting failed commands without identifying the cause.
- Never expose credentials, uploaded PDFs, or private student information.

## Mandatory GitHub Workflow

After every successful implementation:

1. Run `git status --short`.
2. Review relevant changes using `git diff --stat` and targeted diffs.
3. Verify that no secrets, databases, uploaded documents, virtual environments, or generated caches are staged.
4. Stage all safe, task-related changes, including new files.
5. Commit with a meaningful conventional commit message.
6. Push to the configured GitHub remote and current branch.
7. Verify push success.

Never force push, overwrite unrelated user changes, or create unnecessary branches. If tests or push fail, report the actual error and do not claim success.
