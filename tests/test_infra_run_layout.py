"""The Terraform checks in test_infra_run read meaning, not layout.

`terraform fmt` realigns every `=` in a block when one key gets longer, so a check that
matched exact spacing broke on a harmless edit (follow-up 427). These run every check
against copies of infra/app laid out differently, and against copies with one guarded
setting broken, to show the checks still catch what they were written for.
"""

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tests import test_infra_run as infra

ASSIGNMENT = re.compile(r'(?m)^([ \t]*)([\w".-]+)[ \t]*=(?![=>~])[ \t]*')


def padded(text: str) -> str:
    """Every key padded out wide, as fmt does when a long key joins the block."""
    return ASSIGNMENT.sub(lambda m: f"{m[1]}{m[2]:<40} = ", text)


def unaligned(text: str) -> str:
    """No alignment at all: one space either side of every `=`."""
    return ASSIGNMENT.sub(lambda m: f"{m[1]}{m[2]} = ", text)


def tabbed(text: str) -> str:
    """Wider indents and a tab before every `=`."""
    return ASSIGNMENT.sub(lambda m: f"{m[1]}{m[1]}{m[2]}\t= ", text)


LAYOUTS = {"padded": padded, "unaligned": unaligned, "tabbed": tabbed}

CHECKS = {
    name: check
    for name, check in vars(infra).items()
    if name.startswith("test_") and callable(check)
}


def copy_infra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: Callable[[str], str]
) -> Path:
    """Copy infra/app's Terraform, re-laid out, and point test_infra_run at the copy."""
    app = tmp_path / "app"
    app.mkdir()
    for tf in infra.APP_DIR.glob("*.tf"):
        (app / tf.name).write_text(layout(tf.read_text()))
    monkeypatch.setattr(infra, "APP_DIR", app)
    monkeypatch.setattr(infra, "RUN_TF", app / "run.tf")
    monkeypatch.setattr(infra, "IAP_TF", app / "iap.tf")
    return app


def test_the_layouts_really_change_the_terraform() -> None:
    # Guards the test below: a layout that changed nothing would prove nothing.
    for tf in ("main.tf", "run.tf", "iap.tf", "scheduler.tf"):
        text = (infra.APP_DIR / tf).read_text()
        for name, layout in LAYOUTS.items():
            assert layout(text) != text, f"{name} left {tf} as it was"
    assert len(CHECKS) >= 15


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("check", CHECKS)
def test_every_check_passes_whatever_the_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, check: str
) -> None:
    copy_infra(tmp_path, monkeypatch, LAYOUTS[layout])
    CHECKS[check]()


# A guarded setting, broken: (file, pattern, replacement, the check that must catch it).
BREAKS = {
    "admin scales out": (
        "iap.tf",
        r"max_instance_count\s*=\s*1\b",
        "max_instance_count = 3",
        "test_admin_is_iap_only_with_its_own_role",
    ),
    "admin scales to ten": (
        "iap.tf",
        r"max_instance_count\s*=\s*1\b",
        "max_instance_count = 10",
        "test_admin_is_iap_only_with_its_own_role",
    ),
    "api hosts unpinned": (
        "main.tf",
        r"(?m)^\s*ALLOWED_HOSTS\s*=\s*join\(\",\", concat\(\[local\.api_host\].*$",
        "",
        "test_api_answers_only_on_its_own_hosts",
    ),
    "admin takes extra hosts no longer": (
        "iap.tf",
        r"(?m)^\s*var\.admin_extra_hosts,\n",
        "",
        "test_admin_answers_only_on_its_own_hosts",
    ),
    "api host renamed": (
        "main.tf",
        r'api_host\s*=\s*"api-',
        'api_host = "web-',
        "test_api_answers_only_on_its_own_hosts",
    ),
    "api base url not https": (
        "main.tf",
        r'api_base_url\s*=\s*"https://',
        'api_base_url = "http://',
        "test_api_links_and_acceptance_url_share_one_base",
    ),
    "a job loses job_env": (
        "run.tf",
        r"for_each\s*=\s*local\.job_env",
        "for_each = local.api_env",
        "test_jobs_get_categoriser_env",
    ),
    "scheduler may start any job": (
        "scheduler.tf",
        r"name\s*=\s*each\.value\.job\.name",
        "name = each.key",
        "test_scheduler_starts_the_scheduled_sync_job_only",
    ),
    "scheduler map swapped": (
        "scheduler.tf",
        r"for_each\s*=\s*local\.scheduled_jobs\n(\s*name)",
        r"for_each = local.job_env\n\1",
        "test_scheduler_starts_the_scheduled_sync_job_only",
    ),
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("broken", BREAKS)
def test_a_check_still_fails_when_its_setting_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, broken: str
) -> None:
    file, pattern, replacement, check = BREAKS[broken]
    app = copy_infra(tmp_path, monkeypatch, LAYOUTS[layout])
    CHECKS[check]()  # passes before the break, so the break is what fails it
    text, count = re.subn(pattern, replacement, (app / file).read_text(), count=1)
    assert count == 1, f"{broken}: pattern not found in the {layout} {file}"
    (app / file).write_text(text)
    with pytest.raises(AssertionError):
        CHECKS[check]()
