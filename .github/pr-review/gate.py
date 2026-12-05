"""PR review agent, part 2: post Claude's review on the PR and decide whether to merge.

Claude (part 1) only reads the code and returns a JSON verdict. This script holds the write
token, so the decision to merge is made here, by plain rules, never by the model alone.
A PR is merged (squash) only when ALL of these hold:

- Claude's verdict is "approve" and there are no blocking findings (Claude's or ours).
- Our own fixed checks pass (no edited migrations, no hand-edited generated types, no secrets files).
- The PR is from this repository (not a fork), is not a draft, and has no stop label.
- It does not change the review agent or other workflows (a person merges those).
- The head commit is still the one that was reviewed.
- Every required CI check (ci.yml) has passed, and no other check has failed.
- Auto-merge has not been turned off with the PR_AUTO_MERGE repository variable.

Standard library only, so it runs on a bare GitHub runner. See docs/adr/0012-pr-review-agent.md.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

API = "https://api.github.com"
STOP_LABELS = frozenset({"do-not-merge", "skip-auto-merge"})
# Changes here can weaken the agent or CI itself, so a person always merges them.
PROTECTED_PREFIXES = (".github/workflows/", ".github/pr-review/")
SECRET_FILE = re.compile(r"(^|/)(\.env|.*\.pem|.*\.key|id_rsa|id_ed25519|credentials\.json)$")
MAX_INLINE_COMMENTS = 30
SEVERITY_ORDER = {"blocking": 0, "should_fix": 1, "nit": 2}
SEVERITY_LABEL = {"blocking": "🔴 Blocking", "should_fix": "🟠 Should fix", "nit": "⚪ Nit"}
STATUS_ICON = {"pass": "✅", "concern": "🟠", "fail": "🔴", "not_applicable": "➖"}
MARKER = "<!-- kiakia-pr-review-agent -->"


# ---------------------------------------------------------------- data


@dataclass(frozen=True)
class Finding:
    severity: str
    category: str
    title: str
    detail: str
    file: str | None = None
    line: int | None = None
    suggestion: str | None = None
    source: str = "claude"  # "claude" or "rule" (our fixed checks)


@dataclass(frozen=True)
class Review:
    verdict: str
    summary: str
    findings: tuple[Finding, ...]
    checks: tuple[dict[str, str], ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ChangedFile:
    filename: str
    status: str  # added, modified, removed, renamed, copied, changed, unchanged
    patch: str | None = None
    previous_filename: str | None = None


class ReviewFormatError(ValueError):
    """Claude's output did not have the expected shape: fail closed (no merge)."""


# ---------------------------------------------------------------- pure logic (unit tested)


def parse_review(raw: str) -> Review:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReviewFormatError(f"review is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ReviewFormatError("review is not a JSON object")
    verdict = data.get("verdict")
    if verdict not in ("approve", "request_changes"):
        raise ReviewFormatError(f"unknown verdict: {verdict!r}")
    findings = []
    for item in data.get("findings") or []:
        if not isinstance(item, dict) or item.get("severity") not in SEVERITY_ORDER:
            raise ReviewFormatError(f"bad finding: {item!r}")
        line = item.get("line")
        findings.append(
            Finding(
                severity=item["severity"],
                category=str(item.get("category", "other")),
                title=str(item.get("title", "")).strip() or "(no title)",
                detail=str(item.get("detail", "")).strip(),
                file=item.get("file") or None,
                line=line if isinstance(line, int) and line > 0 else None,
                suggestion=item.get("suggestion") or None,
            )
        )
    checks = tuple(c for c in data.get("checks") or [] if isinstance(c, dict))
    return Review(verdict, str(data.get("summary", "")).strip(), tuple(findings), checks)


def commentable_lines(patch: str | None) -> set[int]:
    """Line numbers (new file) that GitHub accepts an inline comment on: added or context lines."""
    lines: set[int] = set()
    if not patch:
        return lines
    new_line = 0
    for row in patch.splitlines():
        hunk = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
        if hunk:
            new_line = int(hunk.group(1))
            continue
        if row.startswith("-") or row.startswith("\\"):
            continue
        lines.add(new_line)
        new_line += 1
    return lines


def rule_findings(files: list[ChangedFile]) -> list[Finding]:
    """Fixed checks that do not depend on the model (ENGINEERING.md sections 6 and 8, ADR 0001)."""
    found: list[Finding] = []
    names = {f.filename for f in files}
    for f in files:
        touched = [f.filename] + ([f.previous_filename] if f.previous_filename else [])
        is_migration = any(n.startswith("migrations/versions/") and n.endswith(".py") for n in touched)
        if f.status != "added" and is_migration:
            found.append(
                Finding(
                    "blocking",
                    "migrations",
                    "An existing migration was changed",
                    f"`{f.filename}` is {f.status}. Migrations that may already be applied must never be "
                    "edited, renamed or deleted (ENGINEERING.md section 6).",
                    file=f.filename,
                    suggestion="Undo the change and add a new migration instead.",
                    source="rule",
                )
            )
        if SECRET_FILE.search(f.filename) and f.status != "removed":
            found.append(
                Finding(
                    "blocking",
                    "security",
                    "A secrets file is in the PR",
                    f"`{f.filename}` looks like a secrets file. Secrets live in `.env` only, which is never "
                    "committed (ENGINEERING.md section 8).",
                    file=f.filename,
                    suggestion="Remove it from the PR and rotate anything it contained.",
                    source="rule",
                )
            )
    schema_changed = "web/src/api/schema.d.ts" in names
    contract_changed = "openapi.yaml" in names
    if schema_changed and not contract_changed:
        found.append(
            Finding(
                "blocking",
                "contract",
                "Generated UI types changed without a contract change",
                "`web/src/api/schema.d.ts` is generated from `openapi.yaml` (ADR 0001) and must not be "
                "edited by hand.",
                file="web/src/api/schema.d.ts",
                suggestion="Change `openapi.yaml`, then run `npm run gen:api` in `web/`.",
                source="rule",
            )
        )
    if contract_changed and not schema_changed:
        found.append(
            Finding(
                "should_fix",
                "contract",
                "Contract changed but the UI types were not regenerated",
                "`openapi.yaml` changed but `web/src/api/schema.d.ts` did not. CI's `check:api` step "
                "will fail if the generated types differ.",
                file="openapi.yaml",
                suggestion="Run `npm run gen:api` in `web/` and commit the result.",
                source="rule",
            )
        )
    return found


def protected_paths(files: list[ChangedFile]) -> list[str]:
    out = []
    for f in files:
        for name in (f.filename, f.previous_filename):
            if name and name.startswith(PROTECTED_PREFIXES):
                out.append(name)
    return sorted(set(out))


def is_blocking(review: Review, rules: list[Finding]) -> bool:
    return review.verdict != "approve" or any(f.severity == "blocking" for f in (*review.findings, *rules))


def ci_state(
    check_runs: list[dict[str, Any]],
    statuses: list[dict[str, Any]],
    required: list[str],
    own: list[str],
) -> tuple[str, str]:
    """Return ("success" | "pending" | "failure", explanation) for the head commit.

    Required checks must exist and succeed. Any other check (except this agent's own jobs)
    that failed also blocks. Neutral and skipped count as passed for non-required checks only.
    """
    latest: dict[str, dict[str, Any]] = {}
    for run in check_runs:
        name = run.get("name", "")
        if name in own:
            continue
        prev = latest.get(name)
        if prev is None or (run.get("started_at") or "") > (prev.get("started_at") or ""):
            latest[name] = run
    for st in statuses:  # legacy commit statuses: newest first per context
        ctx = st.get("context", "")
        if ctx and ctx not in latest and ctx not in own:
            state = st.get("state")
            latest[ctx] = {
                "status": "completed" if state in ("success", "failure", "error") else "in_progress",
                "conclusion": "success" if state == "success" else "failure",
            }
    bad = [
        n
        for n, r in latest.items()
        if r.get("status") == "completed"
        and r.get("conclusion") in ("failure", "cancelled", "timed_out", "action_required", "startup_failure")
    ]
    if bad:
        return "failure", "failed: " + ", ".join(sorted(bad))
    missing = [n for n in required if n not in latest]
    waiting = [n for n in required if n in latest and latest[n].get("status") != "completed"]
    not_success = [
        n
        for n in required
        if n in latest and latest[n].get("status") == "completed" and latest[n].get("conclusion") != "success"
    ]
    if not_success:
        return "failure", "did not succeed: " + ", ".join(not_success)
    if missing or waiting:
        return "pending", "waiting for: " + ", ".join(missing + waiting)
    return "success", "all required checks passed: " + ", ".join(required)


def merge_blockers(
    *,
    blocking: bool,
    pr: dict[str, Any],
    repo: str,
    reviewed_sha: str,
    protected: list[str],
    auto_merge_setting: str,
) -> list[str]:
    """Reasons not to merge that are known before CI finishes. Empty list = may merge once CI is green."""
    reasons = []
    if blocking:
        reasons.append("the review asks for changes")
    if (auto_merge_setting or "").strip().lower() == "off":
        reasons.append("auto-merge is turned off (repository variable `PR_AUTO_MERGE=off`)")
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    if head_repo != repo:
        reasons.append("the PR comes from a fork")
    if pr.get("draft"):
        reasons.append("the PR is a draft")
    if pr.get("state") != "open":
        reasons.append("the PR is not open")
    labels = {lbl.get("name", "").lower() for lbl in pr.get("labels") or []}
    stop = sorted(labels & STOP_LABELS)
    if stop:
        reasons.append("it has the label " + ", ".join(f"`{s}`" for s in stop))
    if protected:
        reasons.append(
            "it changes the review agent or CI ("
            + ", ".join(f"`{p}`" for p in protected[:5])
            + "), so a person must merge it"
        )
    if (pr.get("head") or {}).get("sha") != reviewed_sha:
        reasons.append("new commits arrived after the review (a new review will run)")
    if (pr.get("base") or {}).get("ref") != "main":
        reasons.append("the PR does not target `main`")
    return reasons


def neutralise(text: str) -> str:
    """Stop the model's text from @-mentioning people or closing our markdown in odd ways."""
    return re.sub(r"@(?=[A-Za-z0-9_-])", "@\u200b", text)


def format_finding(f: Finding, *, with_location: bool) -> str:
    where = ""
    if with_location and f.file:
        where = f" `{f.file}{':' + str(f.line) if f.line else ''}`"
    src = " _(fixed rule)_" if f.source == "rule" else ""
    out = f"**{SEVERITY_LABEL[f.severity]} · {f.category}**{where}{src}: {f.title}\n\n{f.detail}"
    if f.suggestion:
        out += f"\n\n**Suggestion:** {f.suggestion}"
    return neutralise(out)


def render_body(
    review: Review,
    rules: list[Finding],
    body_findings: list[Finding],
    inline_count: int,
    blocking: bool,
    gate_reasons: list[str],
) -> str:
    all_findings = [*review.findings, *rules]
    counts = {s: sum(1 for f in all_findings if f.severity == s) for s in SEVERITY_ORDER}
    verdict = "🔴 Changes requested" if blocking else "✅ Approved"
    parts = [
        MARKER,
        "## 🤖 Kiakia PR review agent",
        f"**Verdict: {verdict}** · {counts['blocking']} blocking · {counts['should_fix']} should fix · "
        f"{counts['nit']} nits",
        neutralise(review.summary) if review.summary else "",
    ]
    if review.checks:
        rows = ["| Area | Result | Note |", "|---|---|---|"]
        for c in review.checks:
            note = neutralise(str(c.get("note", ""))).replace("|", "\\|").replace("\n", " ")
            icon = STATUS_ICON.get(str(c.get("status")), "")
            rows.append(f"| {c.get('area', '')} | {icon} {c.get('status', '')} | {note} |")
        parts.append("### Checklist\n" + "\n".join(rows))
    if body_findings:
        parts.append(
            "### Findings\n"
            + "\n\n---\n\n".join(format_finding(f, with_location=True) for f in sort_findings(body_findings))
        )
    if inline_count:
        parts.append(f"_{inline_count} more finding(s) are posted as inline comments on the code._")
    if gate_reasons:
        parts.append(
            "### Merge gate\nI will **not** merge this PR automatically, because "
            + "; ".join(gate_reasons)
            + "."
        )
    else:
        parts.append(
            "### Merge gate\nNo blockers found. I will squash-merge once every CI check has passed "
            "(add the `do-not-merge` label to stop me)."
        )
    parts.append(
        "<sub>Automated review by Claude, checked by fixed rules. It can be wrong: you have the final "
        "say. How it works: `docs/adr/0012-pr-review-agent.md`.</sub>"
    )
    return "\n\n".join(p for p in parts if p)


def sort_findings(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: (SEVERITY_ORDER[f.severity], f.file or "", f.line or 0))


def split_inline(
    findings: list[Finding], files: list[ChangedFile]
) -> tuple[list[dict[str, Any]], list[Finding]]:
    """Inline comments for findings on a line that is in the diff; the rest go in the summary."""
    allowed = {f.filename: commentable_lines(f.patch) for f in files}
    inline: list[dict[str, Any]] = []
    rest: list[Finding] = []
    for f in sort_findings(findings):
        if f.file and f.line and f.line in allowed.get(f.file, set()) and len(inline) < MAX_INLINE_COMMENTS:
            inline.append(
                {
                    "path": f.file,
                    "line": f.line,
                    "side": "RIGHT",
                    "body": format_finding(f, with_location=False),
                }
            )
        else:
            rest.append(f)
    return inline, rest


# ---------------------------------------------------------------- GitHub I/O


class GitHub:
    def __init__(self, token: str, repo: str) -> None:
        self.token = token
        self.repo = repo

    def call(self, method: str, path: str, body: Any = None) -> Any:
        url = path if path.startswith("https://") else f"{API}{path}"
        if not url.startswith(API):
            raise ValueError(f"refusing to call {url}")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 (fixed https host)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 (fixed https host)
            raw = resp.read()
        return json.loads(raw) if raw else None

    def paged(self, path: str, key: str | None = None) -> list[Any]:
        out: list[Any] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, 31):
            chunk = self.call("GET", f"{path}{sep}per_page=100&page={page}")
            items = chunk[key] if key else chunk
            out.extend(items)
            if len(items) < 100:
                break
        return out

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        result = self.call("POST", "/graphql", {"query": query, "variables": variables})
        if result.get("errors"):
            raise RuntimeError("; ".join(e.get("message", "") for e in result["errors"]))
        return result["data"]


def http_error_text(exc: urllib.error.HTTPError) -> str:
    try:
        return f"HTTP {exc.code}: {exc.read().decode()[:500]}"
    except Exception:  # pragma: no cover - best effort message only
        return f"HTTP {exc.code}"


def post_review(
    gh: GitHub, number: int, sha: str, body: str, inline: list[dict[str, Any]], blocking: bool
) -> str:
    """Post the review. Tries the strongest event first, falls back to a plain comment review."""
    events = ["REQUEST_CHANGES", "COMMENT"] if blocking else ["APPROVE", "COMMENT"]
    last_error = ""
    for comments in (inline, []):  # if an inline comment is rejected, put everything in the body
        for event in events:
            payload: dict[str, Any] = {"commit_id": sha, "body": body, "event": event}
            if comments:
                payload["comments"] = comments
            try:
                gh.call("POST", f"/repos/{gh.repo}/pulls/{number}/reviews", payload)
                return event
            except urllib.error.HTTPError as exc:
                last_error = http_error_text(exc)
                log(f"review as {event} with {len(comments)} inline comment(s) refused: {last_error}")
        if comments:
            extra = "\n\n".join(c["body"] for c in comments)
            body = body + "\n\n### Findings on specific lines\n\n" + extra
    raise RuntimeError(f"could not post the review: {last_error}")


def dismiss_old_change_requests(gh: GitHub, number: int) -> None:
    """A new run replaces our earlier 'changes requested', so it doesn't linger after a fix."""
    for r in gh.paged(f"/repos/{gh.repo}/pulls/{number}/reviews"):
        if r.get("state") == "CHANGES_REQUESTED" and MARKER in (r.get("body") or ""):
            try:
                gh.call(
                    "PUT",
                    f"/repos/{gh.repo}/pulls/{number}/reviews/{r['id']}/dismissals",
                    {"message": "Superseded by a newer automated review.", "event": "DISMISS"},
                )
            except urllib.error.HTTPError as exc:
                log(f"could not dismiss review {r['id']}: {http_error_text(exc)}")


def wait_for_ci(gh: GitHub, sha: str, required: list[str], own: list[str], minutes: float) -> tuple[str, str]:
    deadline = time.monotonic() + minutes * 60
    while True:
        runs = gh.paged(f"/repos/{gh.repo}/commits/{sha}/check-runs", key="check_runs")
        statuses = gh.call("GET", f"/repos/{gh.repo}/commits/{sha}/statuses?per_page=100") or []
        state, why = ci_state(runs, statuses, required, own)
        log(f"CI: {state} ({why})")
        if state != "pending" or time.monotonic() > deadline:
            return state, why
        time.sleep(20)


def merge(gh: GitHub, pr: dict[str, Any], sha: str) -> str:
    """Prefer GitHub auto-merge (branch protection keeps the final say); else merge directly."""
    title = f"{pr['title']} (#{pr['number']})"
    try:
        gh.graphql(
            """mutation($id: ID!, $sha: GitObjectID!, $title: String!) {
                 enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH,
                   expectedHeadOid: $sha, commitHeadline: $title}) { clientMutationId } }""",
            {"id": pr["node_id"], "sha": sha, "title": title},
        )
        return "auto-merge enabled: GitHub will squash-merge when branch protection is satisfied"
    except (RuntimeError, urllib.error.HTTPError) as exc:
        log(f"auto-merge not available ({exc}); merging directly because CI has already passed")
    gh.call(
        "PUT",
        f"/repos/{gh.repo}/pulls/{pr['number']}/merge",
        {"merge_method": "squash", "sha": sha, "commit_title": title},
    )
    return "squash-merged"


def comment(gh: GitHub, number: int, text: str) -> None:
    gh.call("POST", f"/repos/{gh.repo}/issues/{number}/comments", {"body": f"{MARKER}\n{text}"})


def log(msg: str) -> None:
    print(msg, flush=True)


def summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    log(text)


def main() -> int:
    env = os.environ
    gh = GitHub(env["GITHUB_TOKEN"], env["GITHUB_REPOSITORY"])
    number = int(env["PR_NUMBER"])
    reviewed_sha = env["REVIEWED_SHA"]
    required = [c.strip() for c in env.get("REQUIRED_CHECKS", "test,web").split(",") if c.strip()]
    own = [c.strip() for c in env.get("OWN_CHECKS", "").split(",") if c.strip()]

    try:
        review = parse_review(env.get("REVIEW_JSON", ""))
    except ReviewFormatError as exc:
        comment(gh, number, f"⚠️ The PR review agent could not read Claude's review ({exc}). Not merging.")
        summary(f"Review unreadable: {exc}. Not merging.")
        return 1

    pr = gh.call("GET", f"/repos/{gh.repo}/pulls/{number}")
    files = [
        ChangedFile(f["filename"], f["status"], f.get("patch"), f.get("previous_filename"))
        for f in gh.paged(f"/repos/{gh.repo}/pulls/{number}/files")
    ]
    rules = rule_findings(files)
    blocking = is_blocking(review, rules)
    protected = protected_paths(files)
    reasons = merge_blockers(
        blocking=blocking,
        pr=pr,
        repo=gh.repo,
        reviewed_sha=reviewed_sha,
        protected=protected,
        auto_merge_setting=env.get("PR_AUTO_MERGE", ""),
    )

    inline, rest = split_inline([*review.findings, *rules], files)
    body = render_body(review, rules, rest, len(inline), blocking, reasons)
    dismiss_old_change_requests(gh, number)
    event = post_review(gh, number, reviewed_sha, body, inline, blocking)
    summary(f"Posted review as {event} ({len(inline)} inline comment(s)). Blocking: {blocking}.")

    if reasons:
        summary("Not merging: " + "; ".join(reasons) + ".")
        return 0

    state, why = wait_for_ci(gh, reviewed_sha, required, own, float(env.get("CI_WAIT_MINUTES", "25")))
    if state != "success":
        text = (
            f"⏸️ Not merging: CI is not green ({why})."
            if state == "failure"
            else f"⏸️ Not merging yet: CI did not finish in time ({why}). Re-run this job when it has."
        )
        comment(gh, number, text)
        summary(text)
        return 0

    # Look again just before merging: labels, draft state and the head commit can change while we wait.
    pr = gh.call("GET", f"/repos/{gh.repo}/pulls/{number}")
    late = merge_blockers(
        blocking=blocking,
        pr=pr,
        repo=gh.repo,
        reviewed_sha=reviewed_sha,
        protected=protected,
        auto_merge_setting=env.get("PR_AUTO_MERGE", ""),
    )
    if late:
        text = "⏸️ Not merging: " + "; ".join(late) + "."
        comment(gh, number, text)
        summary(text)
        return 0

    try:
        outcome = merge(gh, pr, reviewed_sha)
    except urllib.error.HTTPError as exc:
        text = f"⚠️ The review approved this PR and CI passed, but merging failed ({http_error_text(exc)})."
        comment(gh, number, text)
        summary(text)
        return 1
    text = f"✅ Approved by the review agent, {why}. Result: {outcome}."
    comment(gh, number, text)
    summary(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
