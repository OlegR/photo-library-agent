# Git Workflow

This repository follows **GitHub Flow** paired with **Conventional Commits**, designed for clean human + AI-agent collaboration.

## 1. Branching Model

- **`main`**: Always stable, production-ready source of truth. Direct commits to `main` are discouraged/blocked via branch protection.
- **Short-lived working branches**: Always branch off `main` and merge back via Pull Request (PR).

### Branch Naming Convention

`<type>/<short-kebab-description>`

| Prefix | Purpose | Example |
| :--- | :--- | :--- |
| `docs/` | Living specs, PRD, use cases, ADR, README updates | `docs/business-requirements` |
| `feat/` | New feature or agent capability | `feat/exif-indexer` |
| `fix/` | Bug fix | `fix/heic-date-fallback` |
| `refactor/` | Code restructuring without behavior change | `refactor/tools-facade` |
| `test/` | Tests, evals, benchmark datasets | `test/dedup-eval-suite` |
| `chore/` | Tooling, CI/CD, dependencies, repo config | `chore/git-workflow` |

## 2. Commit Messages (Conventional Commits)

Format: `<type>(<optional-scope>): <imperative summary>`

Common types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `ci`.

Examples:
- `docs(prd): define folder structure and naming rules`
- `feat(indexer): extract EXIF DateTimeOriginal for HEIC and MOV`
- `fix(guardrails): block non-sandboxed delete operations`

## 3. Pull Request Lifecycle

1. Create a branch from up-to-date `main`.
2. Make focused changes; keep specs (`docs/`) in sync with behavior changes.
3. Push the branch and open a Pull Request using `.github/pull_request_template.md`.
4. Verify checks (tests/linters when configured) and review the diff.
5. **Squash and merge** (preferred) into `main` and delete the source branch.

## 4. Recommended GitHub Branch Protection (`main`)

In **GitHub → Settings → Rules → Rulesets** (or **Branches → Add branch protection rule** for `main`):
- Require a pull request before merging.
- Require status checks to pass before merging (once CI is added).
- Block force pushes and branch deletions.
