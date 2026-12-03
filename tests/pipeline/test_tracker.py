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


def test_a_line_added_by_hand_after_a_rotation_numbers_past_the_marker(
    tracker: ModuleType,
) -> None:
    # Items up to 40 were given, and 4-40 archived. A line typed in without a stamp must not
    # take 4, or triage would decide on the archived item 4 instead.
    rotated = "- [ ] A <!-- item: 3 -->\n<!-- tracker-last-item: 40 -->\n"
    by_hand = rotated + "- [ ] Typed in by hand\n- [ ] And another\n"
    assert _numbers(tracker, by_hand) == {
        3: (False, "A"),
        41: (False, "Typed in by hand"),
        42: (False, "And another"),
    }
    assert tracker.next_number(by_hand) == 43
    # Wherever it's typed: above the stamped lines too.
    above = "- [ ] Typed at the top\n" + rotated
    assert _numbers(tracker, above) == {41: (False, "Typed at the top"), 3: (False, "A")}
    assert tracker.next_number(above) == 42


def test_lines_added_by_hand_never_share_a_number(tracker: ModuleType) -> None:
    # Two typed lines with a stamped one between them, and one typed above a stamp that's
    # already past the marker: each gets a number nothing else has.
    body = (
        "- [ ] Typed first\n- [ ] Kept <!-- item: 3 -->\n- [ ] Typed second\n"
        "- [ ] Typed above 41\n- [ ] Appended after the rotation <!-- item: 41 -->\n"
        "<!-- tracker-last-item: 40 -->\n"
    )
    numbers = [it.number for it in tracker.items(body)]
    assert numbers == [42, 3, 43, 44, 41]
    assert tracker.next_number(body) == 45


def test_without_a_marker_unstamped_lines_still_go_by_position(tracker: ModuleType) -> None:
    # A tracker that was never rotated keeps the numbers triage already knows: one past the
    # line before, even when a hand edit put the stamps out of order.
    body = "- [ ] Typed at the top\n- [ ] A\n- [ ] B <!-- item: 3 -->\n- [ ] C\n"
    assert [it.number for it in tracker.items(body)] == [1, 2, 3, 4]
    shuffled = "- [ ] A <!-- item: 5 -->\n- [ ] B <!-- item: 3 -->\n- [ ] C\n"
    assert [it.number for it in tracker.items(shuffled)] == [5, 3, 4]


def test_a_marker_of_zero_is_still_a_marker(tracker: ModuleType) -> None:
    # As agent-context.sh and orchestrate.sh read it.
    body = "- [ ] a\n- [ ] e <!-- item: 5 -->\n<!-- tracker-last-item: 0 -->\n"
    assert [it.number for it in tracker.items(body)] == [6, 5]


def test_stamp_unstamped_freezes_hand_typed_numbers(tracker: ModuleType) -> None:
    body = (
        "Intro\r\n- [ ] Typed at the top  \r\n- [x] Kept <!-- item: 3 -->\r\n"
        "<!-- tracker-last-item: 40 -->\r\n- [ ] Typed at the end\r\n"
    )
    stamped = tracker.stamp_unstamped(body)
    assert stamped == (
        "Intro\r\n- [ ] Typed at the top <!-- item: 41 -->\r\n- [x] Kept <!-- item: 3 -->\r\n"
        "<!-- tracker-last-item: 40 -->\r\n- [ ] Typed at the end <!-- item: 42 -->\r\n"
    )
    assert tracker.items(stamped) == tracker.items(body)
    assert tracker.stamp_unstamped(stamped) == stamped


def test_stamp_unstamped_leaves_a_never_rotated_tracker_alone(tracker: ModuleType) -> None:
    assert tracker.stamp_unstamped(TRACKER) == TRACKER


def test_a_hand_added_line_keeps_its_number_through_the_next_rotation(
    tracker: ModuleType,
) -> None:
    rotated = "- [x] A <!-- item: 3 -->\n<!-- tracker-last-item: 40 -->\n- [ ] By hand\n"
    live, archived = tracker.rotate(rotated)
    assert tracker.unticked(live) == {41: "By hand"}
    assert [it.number for it in tracker.items("\n".join(archived))] == [3]
    assert tracker.next_number(live) == 42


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


def _open_backlog(tracker: ModuleType, ticked: int) -> str:
    """Over the threshold on unticked lines alone, plus `ticked` short ticked lines."""
    lines = [
        f"- [ ] Open follow-up {i}, long enough to fill the body {'.' * 60}" for i in range(800)
    ]
    lines += [f"- [x] Done {i:04d} (from #{i:04d})" for i in range(ticked)]
    body = "Intro.\n\n" + "\n".join(lines) + "\n"
    assert len(body.encode()) > tracker.THRESHOLD
    return body


def test_unticked_lines_alone_never_rotate(tracker: ModuleType) -> None:
    assert not tracker.needs_rotation(_open_backlog(tracker, ticked=0))


def test_too_little_ticked_waits_for_more(tracker: ModuleType) -> None:
    # One triage ticking a few items would otherwise make a tiny archive on every merge.
    few = _open_backlog(tracker, ticked=5)
    assert not tracker.needs_rotation(few)
    # Once the ticked lines add up to ROTATE_MIN bytes, they go.
    line = len(b"- [x] Done 0000 (from #0000)\n")
    enough = _open_backlog(tracker, ticked=tracker.ROTATE_MIN // line + 1)
    assert tracker.needs_rotation(enough)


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


# --- the warning below GitHub's cap ------------------------------------------------------


def test_the_warning_level_sits_between_rotation_and_the_cap(tracker: ModuleType) -> None:
    assert tracker.THRESHOLD < tracker.WARN < 65_536


def test_too_big_counts_bytes_past_the_warning_level(tracker: ModuleType) -> None:
    line = "- [ ] An item £ long enough\n"  # the pound sign is two bytes
    body = line * (tracker.WARN // len(line.encode()))
    body += "x" * (tracker.WARN - len(body.encode()))
    assert len(body.encode()) == tracker.WARN
    assert not tracker.too_big(body)
    assert tracker.too_big(body + "x")
