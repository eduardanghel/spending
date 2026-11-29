"""owner_event.decide: what each of the owner's comments, reviews and new issues asks for."""

import importlib.util
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "scripts" / "owner_event.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("owner_event", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


oe = _load()

URL = "https://github.com/o/r/pull/7#issuecomment-1"

PR = oe.Event(
    kind="comment",
    number=7,
    is_pr=True,
    body="please rename this",
    labels=frozenset({"agent-pr"}),
    state="open",
    author_is_owner=True,
    url=URL,
    open_pr=None,
)
ISSUE = replace(PR, number=5, is_pr=False, labels=frozenset(), open_pr=None)
NEW_ISSUE = replace(ISSUE, kind="issue_opened", body="Add budgets")

FEEDBACK = [("add_label", "eddie"), ("add_label", "eddie-new")]


def test_non_owner_does_nothing() -> None:
    assert oe.decide(replace(PR, author_is_owner=False)) == []
    assert oe.decide(replace(NEW_ISSUE, author_is_owner=False)) == []


def test_owner_issue_gets_ready_and_eddie() -> None:
    assert oe.decide(NEW_ISSUE) == [("add_label", "ready"), ("add_label", "eddie")]


def test_owner_issue_with_priority_word() -> None:
    got = oe.decide(replace(NEW_ISSUE, body="Fix login. Priority please"))
    assert got == [("add_label", "ready"), ("add_label", "eddie"), ("add_label", "priority")]


def test_owner_issue_opened_with_priority_label() -> None:
    got = oe.decide(replace(NEW_ISSUE, labels=frozenset({"priority"})))
    assert got == [("add_label", "ready"), ("add_label", "eddie")]
    got = oe.decide(replace(NEW_ISSUE, labels=frozenset({"priority"}), body="priority"))
    assert got == [("add_label", "ready"), ("add_label", "eddie")]


def test_labelled_owner_issue_untouched() -> None:
    assert oe.decide(replace(NEW_ISSUE, labels=frozenset({"ready"}))) == []


def test_claude_mention_is_not_feedback() -> None:
    assert oe.decide(replace(PR, body="@claude please fix the typo")) == []
    assert oe.decide(replace(PR, kind="review_comment", body="@Claude rename it")) == []
    # claude-mention.yml matches a plain substring, so this starts it too.
    assert oe.decide(replace(PR, body="ask @claudebot about it")) == []


def test_claude_mention_in_a_review_is_feedback() -> None:
    # claude-mention.yml doesn't run on reviews, so nothing else would act on it.
    review = replace(PR, kind="review", body="@claude rename this", review_state="commented")
    assert oe.decide(review) == FEEDBACK


def test_open_agent_pr_comment_is_feedback() -> None:
    assert oe.decide(PR) == FEEDBACK


def test_review_and_review_comment_are_feedback() -> None:
    assert oe.decide(replace(PR, kind="review", review_state="changes_requested")) == FEEDBACK
    assert oe.decide(replace(PR, kind="review_comment")) == FEEDBACK


def test_empty_approval_is_not_feedback() -> None:
    assert oe.decide(replace(PR, kind="review", body="", review_state="approved")) == []
    assert oe.decide(replace(PR, kind="review", body="", review_state="changes_requested")) == (
        FEEDBACK
    )


def test_issue_comment_reaches_its_open_pr() -> None:
    got = oe.decide(replace(ISSUE, labels=frozenset({"ready"}), open_pr=12))
    assert got == [("add_label", "eddie@12"), ("add_label", "eddie-new@12")]


def test_comment_during_fix_sets_new_again() -> None:
    pr = replace(PR, labels=frozenset({"agent-pr", "eddie"}))
    assert ("add_label", "eddie-new") in oe.decide(pr)


def test_merged_pr_comment_with_priority_creates_issue() -> None:
    ev = replace(PR, state="merged", body="Priority: this broke totals")
    assert oe.decide(ev) == [("create_priority_issue", URL)]


def test_closed_issue_comment_without_priority_does_nothing() -> None:
    assert oe.decide(replace(ISSUE, state="closed", body="thanks")) == []
    assert oe.decide(replace(ISSUE, state="closed", body="Priority, it recurred")) == [
        ("create_priority_issue", URL)
    ]


def test_priority_must_be_a_whole_word() -> None:
    ev = replace(ISSUE, state="closed", body="we should prioritise this")
    assert oe.decide(ev) == []


def test_verifying_issue_needs_priority_for_a_new_issue() -> None:
    ev = replace(ISSUE, labels=frozenset({"verifying"}), body="not fixed, priority")
    assert oe.decide(ev) == [("create_priority_issue", URL)]
    assert oe.decide(replace(ev, body="not fixed")) == []


def test_closed_unmerged_pr_comment_does_nothing() -> None:
    assert oe.decide(replace(PR, state="closed", body="priority, redo this")) == []


def _labels(*names: str) -> list[dict[str, str]]:
    return [{"name": n} for n in names]


def _comment_payload(issue_extra: dict[str, Any]) -> dict[str, Any]:
    issue = {"number": 5, "state": "open", "labels": _labels("ready"), **issue_extra}
    comment = {"body": "hi", "author_association": "OWNER", "html_url": "u"}
    return {"issue": issue, "comment": comment}


CASES = [
    (
        "issue_comment",
        _comment_payload({}),
        dict(kind="comment", number=5, is_pr=False, state="open", open_pr=12),
    ),
    (
        "issue_comment",
        _comment_payload({"state": "closed", "pull_request": {"merged_at": "2026-01-01"}}),
        dict(kind="comment", number=5, is_pr=True, state="merged", open_pr=None),
    ),
    (
        "pull_request_review",
        {
            "pull_request": {
                "number": 7,
                "state": "closed",
                "merged_at": "2026-01-01",
                "labels": _labels("agent-pr"),
            },
            "review": {
                "body": "",
                "state": "CHANGES_REQUESTED",
                "author_association": "OWNER",
                "html_url": "u",
            },
        },
        dict(kind="review", number=7, is_pr=True, state="merged", review_state="changes_requested"),
    ),
    (
        "issues",
        {
            "issue": {
                "number": 9,
                "state": "open",
                "labels": [],
                "body": "Add budgets",
                "author_association": "OWNER",
                "html_url": "u",
            }
        },
        dict(kind="issue_opened", number=9, is_pr=False, state="open", body="Add budgets"),
    ),
]


@pytest.mark.parametrize(("name", "payload", "expected"), CASES)
def test_build_event_maps_payloads(
    monkeypatch: pytest.MonkeyPatch, name: str, payload: dict[str, Any], expected: dict[str, Any]
) -> None:
    monkeypatch.setattr(oe, "_open_agent_pr", lambda repo, issue: 12)
    ev = oe.build_event(name, payload, "o/r")
    for field, value in expected.items():
        assert getattr(ev, field) == value, field
    assert ev.author_is_owner
    assert ev.url == "u"


def test_comment_on_a_human_task_asks_for_a_reading() -> None:
    task = replace(ISSUE, labels=frozenset({"human-task", "needs-human"}))
    assert oe.decide(task) == [("add_label", "human-reply")]


def test_human_task_reply_beats_the_open_pr_feedback_rule() -> None:
    task = replace(ISSUE, labels=frozenset({"human-task"}), open_pr=12)
    assert oe.decide(task) == [("add_label", "human-reply")]


def test_closed_human_task_or_non_owner_is_ignored() -> None:
    task = replace(ISSUE, labels=frozenset({"human-task"}))
    assert oe.decide(replace(task, state="closed")) == []
    assert oe.decide(replace(task, author_is_owner=False)) == []
    assert oe.decide(replace(task, body="@claude hello")) == []
