# ADR 0012: A PR review agent in CI that reviews every PR and merges only when it is safe

- **Status:** Accepted, 05/12/2026

## Context
Week 3 asks for an agent that automates repetitive development work. Ours is the review and
merge step: every feature branch ends as a PR to `main` (like #11), and each one needs a careful
read against our own rules (ENGINEERING.md, ARCHITECTURE.md, the ADRs) before it is merged.
`ci.yml` already checks what tools can check (ruff with bandit rules, mypy, migrations, tests,
contract lint, generated UI types). What it can't check is judgement: layer rules, missing tests
for new behaviour, personal data handling, logic bugs. That is what a reviewer does.

The risk of an agent that can merge is that it merges something bad: because the model was
wrong, or because text in the PR told it to approve (prompt injection).

## Decision
- **A GitHub Actions workflow, `.github/workflows/pr-review.yml`,** runs on every PR to `main`
  (opened, new commits, reopened). It has two jobs:
  1. **Claude review** uses the official Claude Code GitHub Action with the Opus model
     (override with the `PR_REVIEW_MODEL` repository variable). It follows
     `.github/pr-review/REVIEW_GUIDE.md`: correctness, security (SQL only in
     `adapters/postgres/`, secrets, bandit-style issues), Clean Architecture layers, migrations,
     contract sync (`openapi.yaml` and `web/src/api/schema.d.ts`), tests, and personal data
     (NDPA, ADR 0007 and 0009). It returns a **structured verdict** (`approve` or
     `request_changes`, summary, findings with severity `blocking` / `should_fix` / `nit`,
     a checklist) validated against `.github/pr-review/schema.json`.
     **It has read-only tools (Read, Grep, Glob, `git diff/log/show`) and a read-only token.**
     It cannot comment, push or merge, so a PR can't talk it into doing that.
  2. **Post review and merge gate** is plain Python (`.github/pr-review/gate.py`, unit tested in
     `tests/unit/test_pr_review_gate.py`). It holds the write token, posts the review (summary,
     checklist, inline comments on the changed lines) and decides the merge with fixed rules.
- **Fixed rules that don't trust the model:** an existing migration edited, renamed or deleted;
  a secrets file (`.env`, keys) in the PR; generated UI types edited without a contract change.
  Each is a blocking finding even if Claude approved.
- **Merge only when all of these hold:** verdict `approve`; no blocking finding (Claude's or the
  rules'); same-repo PR (never a fork); not a draft; no `do-not-merge` or `skip-auto-merge`
  label; the PR does not touch `.github/workflows/` or `.github/pr-review/` (a person merges
  changes to CI and to the agent itself); the head commit is still the reviewed one; the `test`
  and `web` jobs of `ci.yml` passed and no other check failed. Labels, draft state and the head
  commit are read again just before merging.
- **How it merges:** squash. It first tries GitHub's **auto-merge**, so branch protection keeps
  the final say; if auto-merge is not available (it needs "Allow auto-merge" in the repository
  settings and a protected `main`), it merges directly, because it has already waited for CI.
- **Review events:** "changes requested" when blocked. When approved it tries an `APPROVE`
  review and falls back to a comment review, because by default GitHub doesn't let Actions
  approve PRs. Its earlier "changes requested" review is dismissed when a new run replaces it.
- **Least privilege:** the review job has `contents: read` and `pull-requests: read`. The gate
  job has the only write scopes, `contents: write` (merge) and `pull-requests: write` (review,
  comments, auto-merge), plus read-only `checks` and `statuses` to see CI results.
  The only secret is `ANTHROPIC_API_KEY`. Without it the workflow warns and does nothing.
- **Off switches:** repository variable `PR_REVIEW_AGENT=off` (no review at all),
  `PR_AUTO_MERGE=off` (review, never merge), a label on one PR, or disabling the workflow.

## Consequences
- ✅ Every PR gets the same thorough review against our own rules, with the reasons on the PR.
- ✅ Safe PRs merge without waiting for a person; risky ones are stopped with a clear reason.
- ✅ The model never holds write access; the merge decision is code we test.
- ➖ The workflow runs from the PR's own files (that's how `pull_request` works), so someone with
  write access could change the rules in their PR. Only people with write access get the secret,
  and the "person merges CI changes" rule stops accidents, but **branch protection on `main`**
  (require a PR, require `test` and `web`) is the real backstop. Turning that on is the owner's call.
- ➖ A merge made with the Actions token does not start a new `ci.yml` run on `main`. CI has
  already passed on the PR's head; a re-run on `main` can be started by hand.
- ➖ Each review costs Anthropic API usage (Opus by default). Use `PR_REVIEW_MODEL` for a
  cheaper model, or turn it off.
- ➖ The model can be wrong in both directions. Findings are a strong first read, not a guarantee;
  the owner can always block with a label or review again.
