"""agent-context.sh's triage brief: which tracker items one triage run is given."""

import importlib.util
import os
import subprocess
import time
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "pipeline" / "scripts" / "agent-context.sh"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["issue", "view"]:
    print(json.dumps({"number": 88, "title": "Follow-ups", "body": os.environ["FAKE_BODY"]}))
elif args[:2] == ["issue", "list"]:
    print("[]")
elif args[:1] == ["api"]:
    print("[]")
else:
    sys.exit(f"fake gh: unexpected call {args}")
"""


def _brief(tmp_path: Path, body: str) -> tuple[list[int], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    output = tmp_path / "output"
    output.touch()
    proc = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "MODE": "triage",
            "NUMBER": "88",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_OUTPUT": str(output),
            "FAKE_BODY": body,
        },
    )
    assert proc.returncode == 0, proc.stderr
    outputs = dict(ln.split("=", 1) for ln in output.read_text().splitlines() if "=" in ln)
    items = [int(n) for n in outputs["triage_items"].split()]
    return items, (work / ".agent" / "tracker.md").read_text()


def _tracker(n: int, ticked: frozenset[int] = frozenset()) -> str:
    lines = [f"- [{'x' if i in ticked else ' '}] Item {i} (from #{i})" for i in range(1, n + 1)]
    return "Follow-ups from merged PRs.\n\n" + "\n".join(lines) + "\n"


def test_oldest_thirty_unticked_items(tmp_path: Path) -> None:
    items, md = _brief(tmp_path, _tracker(40, ticked=frozenset({2})))
    assert items == [1, *range(3, 32)]
    assert md.splitlines()[0] == "1. Item 1 (from #1)"


def test_items_left_for_later_dont_crowd_out_newer_ones(tmp_path: Path) -> None:
    # The last triage, an hour ago, left the oldest 30 for later. The newer items go out.
    later = ",".join(map(str, range(1, 31)))
    body = _tracker(35) + f"<!-- triage-later: {later} at: {int(time.time()) - 3600} -->\n"
    items, _ = _brief(tmp_path, body)
    assert items == [31, 32, 33, 34, 35]


def test_later_items_come_back_after_a_day_behind_the_rest(tmp_path: Path) -> None:
    # Old markers are ignored: only the newest one counts.
    stale = int(time.time()) - 90000
    body = _tracker(5) + "<!-- triage-later: 1,2,3,4,5 at: 1 -->\n"
    body += f"<!-- triage-later: 1,2 at: {stale} -->\n"
    items, _ = _brief(tmp_path, body)
    assert items == [3, 4, 5, 1, 2]


def test_marker_after_crlf_lines(tmp_path: Path) -> None:
    # A body edited in the browser has \r\n line ends.
    body = (_tracker(3) + f"<!-- triage-later: 2 at: {int(time.time())} -->\n").replace(
        "\n", "\r\n"
    )
    items, _ = _brief(tmp_path, body)
    assert items == [1, 3]


def _tracker_module() -> ModuleType:
    path = SCRIPT.with_name("tracker.py")
    spec = importlib.util.spec_from_file_location("tracker", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stamped_items_go_out_by_their_stamp_without_it(tmp_path: Path) -> None:
    body = (
        "Follow-ups.\n\n- [ ] Old one (from #9) <!-- item: 63 -->\n"
        "- [ ] Older wording kept   <!-- item: 75 -->\n"
        "- [ ] Appended later (from #40)\n- [ ]   <!-- item: 90 -->\n"
        "<!-- tracker-last-item: 700 -->\n"
    )
    items, md = _brief(tmp_path, body)
    # The unstamped line numbers past the marker: 76 may belong to an archived item.
    assert items == [63, 75, 701, 90]
    assert md.splitlines() == [
        "63. Old one (from #9)",
        "75. Older wording kept",
        "701. Appended later (from #40)",
        "90. ",
    ]


@pytest.mark.parametrize(
    "body",
    [
        # Typed by hand after a rotation, above and below the stamped lines.
        "- [ ] Typed at the top\n- [ ] Kept (from #9) <!-- item: 3 -->\n"
        "<!-- tracker-last-item: 40 -->\n- [ ] Typed at the end\n",
        # A typed line above a stamp already past the marker, and one between two stamps.
        "- [ ] A\n- [ ] B <!-- item: 3 -->\n- [ ] C\n- [ ] D <!-- item: 41 -->\n- [ ] E\n"
        "<!-- tracker-last-item: 40 -->\n",
        # Two markers, and a ticked line with a stamp, with \r\n line ends.
        "- [x] T <!-- item: 50 -->\r\n<!-- tracker-last-item: 7 -->\r\n- [ ] U\r\n"
        "<!-- tracker-last-item: 12 -->\r\n",
        # A marker of 0 is still a marker.
        "- [ ] a\n- [ ] e <!-- item: 5 -->\n<!-- tracker-last-item: 0 -->\n",
        # Never rotated: one past the line before, even with stamps out of order.
        "- [ ] A <!-- item: 5 -->\n- [ ] B <!-- item: 3 -->\n- [ ] C\n",
    ],
)
def test_the_brief_numbers_typed_lines_as_tracker_py_does(tmp_path: Path, body: str) -> None:
    tracker = _tracker_module()
    items, _ = _brief(tmp_path, body)
    assert items == [it.number for it in tracker.items(body) if not it.ticked]


def test_the_brief_numbers_items_as_apply_triage_does(tmp_path: Path) -> None:
    # After a rotation the brief and apply-triage.py must agree on every unticked number,
    # or a triage would tick the wrong items.
    tracker = _tracker_module()
    lines = [
        f"- [{' ' if i % 9 == 0 else 'x'}] Follow-up {i}, long enough to fill the body (from #{i})"
        + " padding" * 12
        for i in range(1, 270)
    ]
    body = "Follow-ups.\n\n" + "\n".join(lines) + "\n"
    rotated, _ = tracker.rotate(body)
    rotated += (
        f"- [ ] New after the rotation (from #300) {tracker.stamp(tracker.next_number(rotated))}\n"
    )
    expected = sorted(tracker.unticked(rotated))
    assert expected[:3] == [9, 18, 27]
    assert expected[-1] == 270
    items, md = _brief(tmp_path, rotated)
    assert items == expected
    assert md.splitlines()[-1] == "270. New after the rotation (from #300)"
    assert "<!--" not in md
