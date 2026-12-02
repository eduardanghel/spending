"""tracker.py: numbering the Follow-ups tracker's items, and archiving the ticked ones."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline/scripts/tracker.py"

TRACKER = """Non-blocking follow-ups from merged PRs.

- [ ] Cache the FX table (from #12)
- [x] Rename helpers (from #14)
- [ ] Retry the bank sync (from #15)
- [X] Log fewer fields (from #16)
<!-- triage-later: 1 at: 1796229100 -->
"""


@pytest.fixture
def tracker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tracker", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _numbers(tracker: ModuleType, body: str) -> dict[int, tuple[bool, str]]:
    return {it.number: (it.ticked, it.text) for it in tracker.items(body)}


# --- numbering ---------------------------------------------------------------------------


def test_unstamped_lines_are_numbered_by_position(tracker: ModuleType) -> None:
    assert _numbers(tracker, TRACKER) == {
        1: (False, "Cache the FX table (from #12)"),
        2: (True, "Rename helpers (from #14)"),
        3: (False, "Retry the bank sync (from #15)"),
        4: (True, "Log fewer fields (from #16)"),
    }


def test_a_stamp_gives_the_number_and_is_not_part_of_the_text(tracker: ModuleType) -> None:
    body = "- [ ] Cache the FX table (from #12) <!-- item: 63 -->\n- [ ] Next (from #13)\n"
    assert _numbers(tracker, body) == {
        63: (False, "Cache the FX table (from #12)"),
        64: (False, "Next (from #13)"),
    }


def test_unticked_and_tick_go_by_number(tracker: ModuleType) -> None:
    body = "- [ ] A <!-- item: 7 -->\n- [x] B <!-- item: 9 -->\n- [ ] C <!-- item: 12 -->\n"
    assert tracker.unticked(body) == {7: "A", 12: "C"}
    assert tracker.tick(body, {12, 8}) == body.replace("- [ ] C", "- [x] C")


def test_tick_keeps_line_endings_and_text(tracker: ModuleType) -> None:
    crlf = TRACKER.replace("\n", "\r\n")
    assert tracker.tick(crlf, {3}) == crlf.replace("- [ ] Retry", "- [x] Retry")


def test_an_agent_cant_forge_a_stamp(tracker: ModuleType) -> None:
    # Items are cleaned before they're appended, which defuses HTML comments.
    clean = importlib.util.spec_from_file_location("s", SCRIPT.with_name("sanitize.py"))
    assert clean and clean.loader
    sanitize = importlib.util.module_from_spec(clean)
    clean.loader.exec_module(sanitize)
    line = "- [ ] " + sanitize.clean("Fix it <!-- item: 1 -->")
    assert [it.number for it in tracker.items(line)] == [1]
    assert tracker.items(line + "\n- [ ] B\n")[1].number == 2


def test_next_number_follows_the_highest_ever_given(tracker: ModuleType) -> None:
    assert tracker.next_number("Intro.\n") == 1
    assert tracker.next_number(TRACKER) == 5
    # The highest item was archived: the marker still remembers it, so it's never reused.
    rotated = "- [ ] A <!-- item: 3 -->\n<!-- tracker-last-item: 40 -->\n"
    assert tracker.next_number(rotated) == 41


# --- rotation ----------------------------------------------------------------------------


def _big(tracker: ModuleType, n: int = 1500, every: int = 7) -> str:
    """A tracker over the threshold: n items, every `every`-th unticked, as triage leaves it."""
    lines = [
        f"- [{' ' if i % every == 0 else 'x'}] Follow-up number {i}, worded at some length "
        f"so the body grows as the real one does (from #{i})"
        for i in range(1, n + 1)
    ]
    body = "Non-blocking follow-ups from merged PRs.\n\n" + "\n".join(lines) + "\n"
    body += "<!-- triage-later: 7,14 at: 1796229100 -->\n"
    assert len(body.encode()) > tracker.THRESHOLD
    return body


def test_a_small_tracker_is_not_rotated(tracker: ModuleType) -> None:
    assert not tracker.needs_rotation(TRACKER)
    assert tracker.needs_rotation(_big(tracker))


def test_rotation_keeps_every_unticked_number(tracker: ModuleType) -> None:
    body = _big(tracker)
    live, _ = tracker.rotate(body)
    assert tracker.unticked(live) == tracker.unticked(body)
    assert len(live.encode()) < tracker.THRESHOLD
    assert not tracker.needs_rotation(live)


def test_rotation_moves_every_ticked_line_with_its_number(tracker: ModuleType) -> None:
    body = _big(tracker)
    live, archived = tracker.rotate(body)
    ticked = {it.number: it.text for it in tracker.items(body) if it.ticked}
    moved = {it.number: it.text for it in tracker.items("\n".join(archived)) if it.ticked}
    assert moved == ticked
    assert not any(it.ticked for it in tracker.items(live))


def test_rotation_keeps_the_intro_and_the_triage_marker(tracker: ModuleType) -> None:
    live, _ = tracker.rotate(_big(tracker))
    assert live.startswith("Non-blocking follow-ups from merged PRs.\n")
    assert "<!-- triage-later: 7,14 at: 1796229100 -->" in live


def test_items_appended_after_rotation_get_fresh_numbers(tracker: ModuleType) -> None:
    # Item 1500 is ticked and archived; a new item must not take its number.
    body = _big(tracker)
    live, _ = tracker.rotate(body)
    assert tracker.next_number(live) == 1501


def test_rotation_is_stable(tracker: ModuleType) -> None:
    live, _ = tracker.rotate(_big(tracker))
    assert tracker.rotate(live) == (live, [])


def test_a_second_rotation_keeps_the_numbers_too(tracker: ModuleType) -> None:
    live, _ = tracker.rotate(_big(tracker))
    grown = live + "".join(
        f"- [x] Later follow-up {i}, also long enough to matter here, honestly "
        f"{tracker.stamp(tracker.next_number(live) + i)}\n"
        for i in range(600)
    )
    assert tracker.needs_rotation(grown)
    again, archived = tracker.rotate(grown)
    assert tracker.unticked(again) == tracker.unticked(live)
    assert len(archived) == 600
    assert tracker.next_number(again) == tracker.next_number(grown)


def test_archive_bodies_hold_every_line_and_stay_small(tracker: ModuleType) -> None:
    _, archived = tracker.rotate(_big(tracker, n=3000))
    bodies = tracker.archive_bodies(109, archived)
    assert len(bodies) > 1
    assert all(len(b.encode()) <= tracker.ARCHIVE_MAX for b in bodies)
    back = [ln for b in bodies for ln in b.split("\n") if ln.startswith("- [x]")]
    assert back == archived
    assert all(tracker.archive_of(b) == 109 for b in bodies)
    assert tracker.archive_of("<!-- tracker-archive-of: 110 -->") == 110
    assert tracker.archive_of("Just an issue.") is None
