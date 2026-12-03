"""The pipeline's shell scripts parse, and every script run directly can be.

Nothing else in CI runs these scripts before they're live, so a syntax error or a missing
executable bit would only show up when the orchestrator next ran. That is too late, because
a broken orchestrator can't dispatch its own fix.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PIPELINE = ROOT / "pipeline" / "scripts"
PROTECTED = ROOT / ".github" / "workflows" / "scripts"
SHELL = sorted([*PIPELINE.glob("*.sh"), *PROTECTED.glob("*.sh")])

# "$HERE/name" or "$(protected name)" in a script, or a scripts/ path in a workflow, run
# without an interpreter in front of it.
HERE_CALL = re.compile(r'(?P<before>[^\n]*?)"\$HERE/(?P<name>[\w.-]+)"')
PROTECTED_CALL = re.compile(r'"\$\(protected (?P<name>[\w.-]+)\)"')
YAML_CALL = re.compile(
    r"(?P<before>[^\n]*?)(?:ctl/|pipeline/|\.github/workflows/)scripts/(?P<name>\w[\w.-]*)"
)
# Sourcing a script (`. file` or `source file`) runs it in the caller's shell, like an
# interpreter would, so it needs no executable bit either.
INTERPRETER = re.compile(r"(python3( -I)?|bash|sh|(^|\s)(source|\.))\s*$")


def _direct_calls() -> set[str]:
    names = set()
    for script in PIPELINE.glob("*.sh"):
        text = script.read_text()
        for m in HERE_CALL.finditer(text):
            if not INTERPRETER.search(m.group("before")):
                names.add(m.group("name"))
        names |= {m.group("name") for m in PROTECTED_CALL.finditer(text)}
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        for m in YAML_CALL.finditer(workflow.read_text()):
            if not INTERPRETER.search(m.group("before")):
                names.add(m.group("name"))
    return names


def _find(name: str) -> Path:
    for d in (PROTECTED, PIPELINE):
        if (d / name).exists():
            return d / name
    raise AssertionError(f"{name} is called, but it's in neither scripts directory")


def test_there_are_scripts_to_check() -> None:
    assert len(SHELL) >= 5
    assert "orchestrate.sh" in _direct_calls()


@pytest.mark.parametrize("script", SHELL, ids=lambda p: p.name)
def test_shell_parses(script: Path) -> None:
    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", sorted(_direct_calls()))
def test_direct_calls_are_runnable(name: str) -> None:
    path = _find(name)
    assert path.stat().st_mode & 0o111, f"{path} is run directly but isn't executable"
    assert path.read_text().startswith("#!"), f"{path} is run directly but has no shebang"


def test_no_pipeline_script_shadows_a_protected_one() -> None:
    # Agent runs copy both directories into one, so a same-named pipeline/ script could
    # otherwise stand in for one that guards the security model.
    clash = {p.name for p in PIPELINE.iterdir()} & {p.name for p in PROTECTED.iterdir()}
    assert clash <= {"__pycache__"}


def test_shellcheck() -> None:
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck isn't installed")
    result = subprocess.run(
        ["shellcheck", "-S", "warning", *map(str, SHELL)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout


def test_agent_result_schema_survives_shell_quoting() -> None:
    # claude_args is split like a shell command line, and the schema sits in single
    # quotes. An apostrophe in any description ends the quote early, so Claude gets
    # half a schema and every agent run fails before it starts.
    import json
    import shlex

    workflow = (ROOT / ".github" / "workflows" / "agent.yml").read_text()
    line = next(ln for ln in workflow.splitlines() if "--json-schema" in ln)
    args = shlex.split(line.strip())
    schema = args[args.index("--json-schema") + 1]
    assert isinstance(json.loads(schema), dict)
