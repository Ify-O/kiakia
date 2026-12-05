"""The PR review agent's merge gate (.github/pr-review/gate.py): the rules that decide a merge."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

GATE_PATH = Path(__file__).resolve().parents[2] / ".github" / "pr-review" / "gate.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pr_review_gate", GATE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["pr_review_gate"] = module
    spec.loader.exec_module(module)
    return module


gate = _load()
REPO = "Ify-O/kiakia"
SHA = "abc123"


def review_json(verdict="approve", findings=None):
    return json.dumps(
        {"verdict": verdict, "summary": "Adds a thing.", "findings": findings or [], "checks": []}
    )


def pr(**overrides):
    base = {
        "state": "open",
        "draft": False,
        "labels": [],
        "head": {"sha": SHA, "repo": {"full_name": REPO}},
        "base": {"ref": "main"},
    }
    base.update(overrides)
    return base


def blockers(**kw):
    args = {
        "blocking": False,
        "pr": pr(),
        "repo": REPO,
        "reviewed_sha": SHA,
        "protected": [],
        "auto_merge_setting": "",
    }
    args.update(kw)
    return gate.merge_blockers(**args)


# ---- parsing Claude's output (fail closed)


def test_parse_review_reads_verdict_and_findings():
    raw = review_json(
        findings=[
            {"severity": "nit", "category": "tests", "title": "t", "detail": "d", "file": "a.py", "line": 3}
        ]
    )
    review = gate.parse_review(raw)
    assert review.verdict == "approve"
    assert review.findings[0].file == "a.py"
    assert review.findings[0].line == 3


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        json.dumps({"verdict": "lgtm", "findings": []}),
        review_json(findings=[{"severity": "critical", "title": "x"}]),
    ],
)
def test_unreadable_review_is_rejected(raw):
    with pytest.raises(gate.ReviewFormatError):
        gate.parse_review(raw)


def test_approve_with_a_blocking_finding_still_blocks():
    review = gate.parse_review(
        review_json(findings=[{"severity": "blocking", "category": "security", "title": "t", "detail": "d"}])
    )
    assert gate.is_blocking(review, [])


def test_request_changes_blocks_even_without_findings():
    assert gate.is_blocking(gate.parse_review(review_json("request_changes")), [])


def test_clean_approve_does_not_block():
    assert not gate.is_blocking(gate.parse_review(review_json()), [])


# ---- fixed rules


def test_editing_an_existing_migration_is_blocking():
    files = [gate.ChangedFile("migrations/versions/0006_customer_details_and_consent.py", "modified")]
    [finding] = gate.rule_findings(files)
    assert finding.severity == "blocking"
    assert finding.category == "migrations"


def test_renaming_or_deleting_a_migration_is_blocking():
    renamed = gate.ChangedFile(
        "migrations/versions/0099_new.py", "renamed", previous_filename="migrations/versions/0006_old.py"
    )
    removed = gate.ChangedFile("migrations/versions/0006_old.py", "removed")
    assert all(f.severity == "blocking" for f in gate.rule_findings([renamed, removed]))
    assert len(gate.rule_findings([renamed, removed])) == 2


def test_adding_a_new_migration_is_fine():
    assert gate.rule_findings([gate.ChangedFile("migrations/versions/0008_new.py", "added")]) == []


def test_committed_env_file_is_blocking():
    [finding] = gate.rule_findings([gate.ChangedFile(".env", "added")])
    assert finding.category == "security"
    assert gate.rule_findings([gate.ChangedFile(".env.example", "modified")]) == []


def test_hand_edited_generated_types_are_blocking():
    [finding] = gate.rule_findings([gate.ChangedFile("web/src/api/schema.d.ts", "modified")])
    assert finding.severity == "blocking"


def test_contract_change_without_types_is_flagged_and_together_is_fine():
    [finding] = gate.rule_findings([gate.ChangedFile("openapi.yaml", "modified")])
    assert finding.severity == "should_fix"
    both = [
        gate.ChangedFile("openapi.yaml", "modified"),
        gate.ChangedFile("web/src/api/schema.d.ts", "modified"),
    ]
    assert gate.rule_findings(both) == []


def test_workflow_changes_are_protected():
    files = [
        gate.ChangedFile(".github/workflows/ci.yml", "modified"),
        gate.ChangedFile("kiakia/x.py", "added"),
    ]
    assert gate.protected_paths(files) == [".github/workflows/ci.yml"]


# ---- merge blockers known before CI


def test_nothing_blocks_a_clean_same_repo_pr():
    assert blockers() == []


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({"blocking": True}, "asks for changes"),
        ({"auto_merge_setting": "OFF"}, "turned off"),
        ({"pr": pr(head={"sha": SHA, "repo": {"full_name": "someone/fork"}})}, "fork"),
        ({"pr": pr(draft=True)}, "draft"),
        ({"pr": pr(labels=[{"name": "do-not-merge"}])}, "do-not-merge"),
        ({"pr": pr(labels=[{"name": "skip-auto-merge"}])}, "skip-auto-merge"),
        ({"protected": [".github/workflows/pr-review.yml"]}, "a person must merge"),
        ({"reviewed_sha": "older"}, "new commits"),
        ({"pr": pr(base={"ref": "dev"})}, "does not target"),
        ({"pr": pr(state="closed")}, "not open"),
    ],
)
def test_each_rule_stops_the_merge(kw, expected):
    reasons = blockers(**kw)
    assert any(expected in r for r in reasons), reasons


# ---- CI state


def run(name, status="completed", conclusion="success", started="2026-12-05T10:00:00Z"):
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": started}


OWN = ["Claude review", "Post review and merge gate"]


def test_ci_green_when_required_checks_pass():
    state, _ = gate.ci_state(
        [run("test"), run("web"), run("Claude review", "in_progress", None)], [], ["test", "web"], OWN
    )
    assert state == "success"


def test_ci_pending_while_required_check_runs_or_is_missing():
    assert gate.ci_state([run("test", "in_progress", None)], [], ["test", "web"], OWN)[0] == "pending"


def test_ci_failure_if_any_check_failed_even_not_required():
    runs = [run("test"), run("web"), run("lint-extra", conclusion="failure")]
    assert gate.ci_state(runs, [], ["test", "web"], OWN)[0] == "failure"


def test_required_check_skipped_is_not_success():
    assert (
        gate.ci_state([run("test"), run("web", conclusion="skipped")], [], ["test", "web"], OWN)[0]
        == "failure"
    )


def test_rerun_that_passed_replaces_the_old_failure():
    runs = [run("test", conclusion="failure", started="2026-12-05T09:00:00Z"), run("test"), run("web")]
    assert gate.ci_state(runs, [], ["test", "web"], OWN)[0] == "success"


def test_failed_legacy_status_blocks():
    statuses = [{"context": "deploy/preview", "state": "failure"}]
    assert gate.ci_state([run("test"), run("web")], statuses, ["test", "web"], OWN)[0] == "failure"


# ---- inline comments only where GitHub accepts them


PATCH = "@@ -1,3 +1,4 @@\n line one\n-old two\n+new two\n+added three\n line four"


def test_commentable_lines_follow_the_new_file():
    assert gate.commentable_lines(PATCH) == {1, 2, 3, 4}
    assert gate.commentable_lines(None) == set()


def test_findings_outside_the_diff_go_in_the_summary():
    review = gate.parse_review(
        review_json(
            findings=[
                {
                    "severity": "nit",
                    "category": "other",
                    "title": "in",
                    "detail": "d",
                    "file": "a.py",
                    "line": 3,
                },
                {
                    "severity": "nit",
                    "category": "other",
                    "title": "out",
                    "detail": "d",
                    "file": "a.py",
                    "line": 40,
                },
                {"severity": "nit", "category": "other", "title": "nofile", "detail": "d"},
            ]
        )
    )
    inline, rest = gate.split_inline(list(review.findings), [gate.ChangedFile("a.py", "modified", PATCH)])
    assert [c["line"] for c in inline] == [3]
    assert {f.title for f in rest} == {"out", "nofile"}


def test_model_text_cannot_mention_people():
    assert "@​someone" in gate.neutralise("ping @someone please")


def test_body_states_the_gate_decision():
    review = gate.parse_review(review_json())
    body = gate.render_body(review, [], [], 0, False, ["it has the label `do-not-merge`"])
    assert "will **not** merge" in body
    assert "Approved" in body
