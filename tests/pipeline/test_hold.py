"""hold.plan_hold: what is held while Eddie's priority issue lands, and how it's released."""

import importlib.util
import json
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "hold.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hold", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hold = _load()

HELD_AT = "2026-11-28T10:00:00Z"
BEFORE = "2026-11-28T09:00:00Z"
AFTER = "2026-11-28T11:00:00Z"

# Priority issue #91, not built yet.
PRIORITY = hold.PriorityIssue(
    number=91, labels=frozenset({"ready", "eddie", "priority"}), pr_state="none"
)
# An ordinary agent PR #20 for issue #16.
OTHER = hold.Pr(number=20, labels=frozenset({"agent-pr"}), issue=16)
HELD_OTHER = replace(OTHER, labels=frozenset({"agent-pr", "held"}), held_at=HELD_AT)
EMPTY = hold.HoldState(priority=[], prs=[], partial=[])


def _held_comment(n: int) -> tuple[str, str, str]:
    return ("comment", "pr/20", f"Held for #{n}, Eddie's correction")


def test_holds_other_prs_while_priority_open() -> None:
    own = hold.Pr(number=95, labels=frozenset({"agent-pr"}), issue=91)
    state = hold.HoldState(
        priority=[replace(PRIORITY, pr_state="open")], prs=[OTHER, own], partial=[]
    )
    assert hold.plan_hold(state) == [("add_label", "pr/20", "held"), _held_comment(91)]


def test_never_holds_deploy_failure() -> None:
    fix = hold.Pr(number=30, labels=frozenset({"agent-pr", "deploy-failure"}), issue=29)
    state = hold.HoldState(priority=[PRIORITY], prs=[fix], partial=[])
    assert hold.plan_hold(state) == []


def test_holds_partial_builds() -> None:
    state = hold.HoldState(priority=[PRIORITY], prs=[], partial=[16, 17])
    assert hold.plan_hold(state) == [
        ("add_label", "issue/16", "held"),
        ("add_label", "issue/17", "held"),
    ]
    # Already held, or the priority issue's own partial build: nothing to do.
    state = replace(state, partial=[16, 91], held_issues=[hold.HeldIssue(16, HELD_AT)])
    assert hold.plan_hold(state) == []


def test_hold_stays_while_priority_needs_human() -> None:
    waiting = replace(PRIORITY, labels=PRIORITY.labels | {"needs-human"}, pr_state="open")
    state = hold.HoldState(priority=[waiting], prs=[HELD_OTHER], partial=[])
    assert hold.plan_hold(state) == []


def test_release_after_merge_marks_correction() -> None:
    merged = replace(
        PRIORITY, labels=frozenset({"priority", "verifying"}), pr_state="merged", merged_at=AFTER
    )
    state = hold.HoldState(
        priority=[merged],
        prs=[HELD_OTHER],
        partial=[],
        held_issues=[hold.HeldIssue(17, HELD_AT)],
    )
    # held comes off last, so a pass that dies halfway can't release uncorrected work. The
    # comment comes just before it, so a pass that keeps failing doesn't repeat it.
    assert hold.plan_hold(state) == [
        ("add_label", "pr/20", "correction"),
        ("set_review_failure", "pr/20", "Bring in line with Eddie's correction #91"),
        ("comment", "pr/20", "#91 (Eddie's correction) has merged. Bring this PR in line with it."),
        ("remove_label", "pr/20", "held"),
        ("add_label", "issue/17", "correction"),
        ("remove_label", "issue/17", "held"),
    ]


def test_release_after_merge_before_hold_is_plain() -> None:
    # A correction that merged before this PR was held is already part of its base.
    merged = replace(PRIORITY, pr_state="merged", merged_at=BEFORE)
    state = hold.HoldState(priority=[merged], prs=[HELD_OTHER], partial=[])
    assert hold.plan_hold(state) == [("remove_label", "pr/20", "held")]


def test_release_after_close_without_merge_is_plain() -> None:
    closed = replace(PRIORITY, pr_state="closed")
    state = hold.HoldState(priority=[closed], prs=[HELD_OTHER], partial=[])
    assert hold.plan_hold(state) == [("remove_label", "pr/20", "held")]
    # The issue itself closed, its PR never opened.
    state = replace(state, priority=[replace(PRIORITY, open=False)])
    assert hold.plan_hold(state) == [("remove_label", "pr/20", "held")]


def test_release_when_priority_label_removed_is_plain() -> None:
    unlabelled = replace(PRIORITY, labels=frozenset({"ready", "eddie"}), pr_state="open")
    state = hold.HoldState(
        priority=[unlabelled], prs=[HELD_OTHER], partial=[], held_issues=[hold.HeldIssue(17, None)]
    )
    assert hold.plan_hold(state) == [
        ("remove_label", "pr/20", "held"),
        ("remove_label", "issue/17", "held"),
    ]
    # Once unlabelled it isn't listed at all.
    assert hold.plan_hold(replace(state, priority=[])) == hold.plan_hold(state)


def test_release_after_no_change_is_plain() -> None:
    no_change = replace(PRIORITY, labels=frozenset({"eddie", "priority", "verifying"}))
    state = hold.HoldState(priority=[no_change], prs=[HELD_OTHER], partial=[])
    assert hold.plan_hold(state) == [("remove_label", "pr/20", "held")]


def test_already_held_gets_no_second_comment() -> None:
    state = hold.HoldState(priority=[PRIORITY], prs=[HELD_OTHER], partial=[])
    assert hold.plan_hold(state) == []


def test_two_priority_issues_keep_hold_until_both_done() -> None:
    first = replace(PRIORITY, pr_state="merged", merged_at=AFTER)
    second = replace(PRIORITY, number=92)
    late = replace(OTHER, number=21, issue=18)
    state = hold.HoldState(priority=[first, second], prs=[HELD_OTHER, late], partial=[])
    # #20 stays held; #21 opened since, and is held for the one still open.
    assert hold.plan_hold(state) == [
        ("add_label", "pr/21", "held"),
        ("comment", "pr/21", "Held for #92, Eddie's correction"),
    ]
    # Both done: #20 must still be brought in line with the one that merged.
    done = replace(state, priority=[first, replace(second, pr_state="closed")], prs=[HELD_OTHER])
    assert ("add_label", "pr/20", "correction") in hold.plan_hold(done)


def test_unstartable_priority_does_not_hold() -> None:
    noted = replace(PRIORITY, labels=PRIORITY.labels | {"hold"})
    unready = replace(PRIORITY, labels=frozenset({"eddie", "priority"}))
    for p in (noted, unready):
        state = hold.HoldState(priority=[p], prs=[OTHER, HELD_OTHER], partial=[16])
        assert hold.plan_hold(state) == [("remove_label", "pr/20", "held")]
        assert hold.holding(state) == []
    # Once it has a PR, it is being built whatever its labels say.
    started = replace(unready, pr_state="open")
    assert hold.holding(hold.HoldState(priority=[started], prs=[], partial=[])) == [91]


def test_failed_corrections_apply_keeps_hold() -> None:
    # The merged correction went to needs-human: keep what's held, hold nothing new.
    stuck = replace(
        PRIORITY,
        labels=frozenset({"priority", "verifying", "needs-human"}),
        pr_state="merged",
        merged_at=AFTER,
    )
    late = replace(OTHER, number=21, issue=18)
    state = hold.HoldState(priority=[stuck], prs=[HELD_OTHER, late], partial=[17])
    assert hold.plan_hold(state) == []
    assert hold.holding(state) == [91]


MERGED = replace(
    PRIORITY, labels=frozenset({"priority", "verifying"}), pr_state="merged", merged_at=AFTER
)


def test_unapplied_corrections_keep_hold() -> None:
    # Merged, but its corrections file isn't applied yet: releasing now would bring held
    # work in line with issues that haven't been rewritten.
    pending = replace(MERGED, unapplied_pr=95)
    late = replace(OTHER, number=21, issue=18)
    state = hold.HoldState(priority=[pending], prs=[HELD_OTHER, late], partial=[17])
    assert hold.plan_hold(state) == []
    assert hold.holding(state) == [91]
    assert hold.pending_corrections(state) == [(91, 95)]


def test_pending_corrections_skip_what_eddie_is_looking_at() -> None:
    for label in ("needs-human", "hold"):
        stuck = replace(MERGED, labels=MERGED.labels | {label}, unapplied_pr=95)
        state = hold.HoldState(priority=[stuck], prs=[HELD_OTHER], partial=[])
        assert hold.pending_corrections(state) == []
    # Applied: nothing pending, and the hold is released.
    state = hold.HoldState(priority=[MERGED], prs=[HELD_OTHER], partial=[])
    assert hold.pending_corrections(state) == []
    assert ("remove_label", "pr/20", "held") in hold.plan_hold(state)


def test_holding_lists_active_priority_issues() -> None:
    state = hold.HoldState(
        priority=[PRIORITY, replace(PRIORITY, number=92, pr_state="closed")], prs=[], partial=[]
    )
    assert hold.holding(state) == [91]
    assert hold.holding(EMPTY) == []


class FakeGh:
    """Answers gather()'s gh calls from canned data, keyed on the first distinctive args."""

    def __init__(self, applied: bool, files: list[str]) -> None:
        self.applied = applied
        self.files = files

    def __call__(self, *args: str) -> str:
        a = list(args)
        if a[:2] == ["pr", "list"]:
            return json.dumps(
                [
                    {
                        "number": 95,
                        "headRefName": "claude/issue-91",
                        "state": "MERGED",
                        "mergedAt": AFTER,
                        "labels": [],
                    },
                    {
                        "number": 20,
                        "headRefName": "claude/issue-16",
                        "state": "OPEN",
                        "mergedAt": None,
                        "labels": [{"name": "agent-pr"}, {"name": "held"}],
                    },
                ]
            )
        if a[:2] == ["issue", "list"] and "priority" in a:
            labels = [{"name": "priority"}, {"name": "verifying"}]
            return json.dumps([{"number": 91, "labels": labels, "state": "OPEN"}])
        if a[:2] == ["issue", "list"]:
            return json.dumps([{"number": 91, "labels": [{"name": "priority"}]}])
        if a[:3] == ["pr", "view", "95"]:
            return "\n".join(self.files)
        if a[0] == "api" and a[1].endswith("/issues/91/comments"):
            return "<!-- corrections-applied: 95 -->" if self.applied else "Merged in #95."
        if a[0] == "api" and a[1].endswith("/timeline"):
            return HELD_AT
        if a[0] == "api" and a[1].endswith("/branches"):
            return ""
        raise AssertionError(f"unexpected gh call {a}")


def test_gather_finds_unapplied_corrections(monkeypatch: pytest.MonkeyPatch) -> None:
    corrections = ["src/x.py", "docs/plans/corrections/91.issues.json"]
    monkeypatch.setattr(hold, "gh", FakeGh(applied=False, files=corrections))
    assert hold.gather("o/r").priority[0].unapplied_pr == 95
    monkeypatch.setattr(hold, "gh", FakeGh(applied=True, files=corrections))
    assert hold.gather("o/r").priority[0].unapplied_pr is None
    monkeypatch.setattr(hold, "gh", FakeGh(applied=False, files=["src/x.py"]))
    assert hold.gather("o/r").priority[0].unapplied_pr is None


def test_pipeline_bug_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    # A pipeline bug's PR is never held, and one held earlier is let go.
    fix = hold.Pr(number=41, labels=frozenset({"agent-pr", "pipeline"}), issue=40)
    was_held = hold.Pr(number=42, labels=frozenset({"agent-pr", "pipeline", "held"}), issue=43)
    state = hold.HoldState(priority=[PRIORITY], prs=[fix, was_held], partial=[])
    assert hold.plan_hold(state) == [("remove_label", "pr/42", "held")]

    # Its PR inherits the issue's label, and its partial build isn't held either.
    pipeline = [{"name": "pipeline"}, {"name": "bug"}, {"name": "ready"}]

    def fake_gh(*args: str) -> str:
        a = list(args)
        if a[:2] == ["pr", "list"]:
            pr = {"number": 44, "headRefName": "claude/issue-45", "state": "OPEN"}
            return json.dumps([pr | {"mergedAt": None, "labels": [{"name": "agent-pr"}]}])
        if a[:2] == ["issue", "list"] and "priority" in a:
            labels = [{"name": "priority"}, {"name": "ready"}]
            return json.dumps([{"number": 91, "labels": labels, "state": "OPEN"}])
        if a[:2] == ["issue", "list"]:
            return json.dumps(
                [
                    {"number": 91, "labels": [{"name": "priority"}, {"name": "ready"}]},
                    {"number": 40, "labels": pipeline},
                    {"number": 45, "labels": pipeline},
                    {"number": 16, "labels": [{"name": "ready"}]},
                ]
            )
        if a[0] == "api" and a[1].endswith("/branches"):
            return "claude/issue-40\nclaude/issue-16"
        raise AssertionError(f"unexpected gh call {a}")

    monkeypatch.setattr(hold, "gh", fake_gh)
    gathered = hold.gather("o/r")
    assert gathered.partial == [16]
    assert hold.plan_hold(gathered) == [("add_label", "issue/16", "held")]


def _flight(**labels: tuple[str, ...]) -> dict[int, frozenset[str]]:
    return {int(n.removeprefix("i")): frozenset(ls) for n, ls in labels.items()}


def test_in_flight_items_are_held_when_priority_starts() -> None:
    # Runs already going when Eddie's correction arrives finish, but their work is held, so
    # at release it's brought in line like everything else. Only builds and agent PRs are:
    # never the priority issue itself, a deploy fix, a pipeline bug, a plan or a verify.
    issues = _flight(
        i16=("ready", "in-progress"),
        i17=("ready",),
        i91=("ready", "eddie", "priority", "in-progress"),
        i29=("bug", "ready", "in-progress", "deploy-failure"),
        i40=("bug", "ready", "in-progress", "pipeline"),
        i50=("kind:plan", "ready", "in-progress"),
        i60=("verifying", "in-progress"),
    )
    state = hold.HoldState(
        priority=[PRIORITY],
        prs=[OTHER],
        partial=[17],
        open_issues=issues,
        in_flight=[16, 17, 91, 29, 40, 50, 60, 20],
    )
    assert hold.plan_hold(state) == [
        ("add_label", "pr/20", "held"),
        _held_comment(91),
        ("add_label", "issue/17", "held"),
        ("add_label", "issue/16", "held"),
    ]
    # Already held: nothing more to do.
    already = [hold.HeldIssue(16, HELD_AT), hold.HeldIssue(17, HELD_AT)]
    assert hold.plan_hold(replace(state, prs=[HELD_OTHER], held_issues=already)) == []
    # No priority issue active: in-flight work runs as usual.
    assert hold.plan_hold(replace(state, priority=[])) == []


def test_held_work_stays_held_until_its_run_ends() -> None:
    # A build that finishes after `correction` went on would take it off without having
    # seen the correction, and a review could approve over the failed status. So each is
    # released once its run is done.
    state = hold.HoldState(
        priority=[MERGED],
        prs=[HELD_OTHER],
        partial=[],
        held_issues=[hold.HeldIssue(17, HELD_AT)],
        open_issues=_flight(i16=("ready",), i17=("ready", "in-progress", "held")),
        in_flight=[17, 20],
    )
    assert hold.plan_hold(state) == []
    assert hold.plan_hold(replace(state, in_flight=[20])) == [
        ("add_label", "issue/17", "correction"),
        ("remove_label", "issue/17", "held"),
    ]


def test_released_build_hands_its_correction_to_its_pr() -> None:
    # Its run opened a PR after the hold ended, so only the issue was held. The PR is the
    # work now, so the PR is what gets brought in line.
    state = hold.HoldState(
        priority=[MERGED],
        prs=[OTHER],
        partial=[],
        held_issues=[hold.HeldIssue(16, HELD_AT)],
    )
    assert hold.plan_hold(state) == [
        ("add_label", "pr/20", "correction"),
        ("set_review_failure", "pr/20", "Bring in line with Eddie's correction #91"),
        ("comment", "pr/20", "#91 (Eddie's correction) has merged. Bring this PR in line with it."),
        ("remove_label", "issue/16", "held"),
    ]
    # Both held: the PR is released once, and the issue only loses `held`.
    both = replace(state, prs=[HELD_OTHER])
    assert hold.plan_hold(both) == [
        ("add_label", "pr/20", "correction"),
        ("set_review_failure", "pr/20", "Bring in line with Eddie's correction #91"),
        ("comment", "pr/20", "#91 (Eddie's correction) has merged. Bring this PR in line with it."),
        ("remove_label", "pr/20", "held"),
        ("remove_label", "issue/16", "held"),
    ]


def test_held_build_waits_for_its_prs_run() -> None:
    # Its PR has a run going (a review, say), so handing it the correction now could be
    # undone by that run. Both wait until it ends.
    state = hold.HoldState(
        priority=[MERGED],
        prs=[OTHER],
        partial=[],
        held_issues=[hold.HeldIssue(16, HELD_AT)],
        in_flight=[20],
    )
    assert hold.plan_hold(state) == []


def test_correction_handed_to_a_pr_is_not_handed_twice() -> None:
    # A pass that died after the PR got `correction` but before the issue lost `held`:
    # the next pass only finishes the release, with no second comment or failed status.
    corrected = replace(OTHER, labels=OTHER.labels | {"correction"})
    state = hold.HoldState(
        priority=[MERGED],
        prs=[corrected],
        partial=[],
        held_issues=[hold.HeldIssue(16, HELD_AT)],
    )
    assert hold.plan_hold(state) == [("remove_label", "issue/16", "held")]
