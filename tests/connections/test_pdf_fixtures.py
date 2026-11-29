import importlib.util
from pathlib import Path
from types import ModuleType

import pdfplumber
import pytest

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _load(folder: str) -> ModuleType:
    script = FIXTURES / folder / "make_fixtures.py"
    spec = importlib.util.spec_from_file_location(f"make_{folder}", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pages(path: Path) -> list[str]:
    with pdfplumber.open(path) as pdf:
        return [page.extract_text() or "" for page in pdf.pages]


@pytest.mark.parametrize("folder", ["alpian_pdf", "robinhood_pdf"])
def test_fixtures_are_current(folder: str, tmp_path: Path) -> None:
    _load(folder).make(tmp_path)
    committed = sorted(p.name for p in (FIXTURES / folder).glob("*.pdf"))
    assert committed
    assert sorted(p.name for p in tmp_path.glob("*.pdf")) == committed
    for name in committed:
        assert _pages(tmp_path / name) == _pages(FIXTURES / folder / name), name


@pytest.mark.parametrize(
    ("folder", "copy"), [("alpian_pdf", "alpian.pdf"), ("robinhood_pdf", "robinhood.pdf")]
)
def test_acceptance_copies_match(folder: str, copy: str) -> None:
    # The staging image has no fpdf2, so the acceptance suite reads committed copies.
    original = FIXTURES / folder / "statement.pdf"
    assert (FIXTURES.parent / "acceptance" / "fixtures" / "statements" / copy).read_bytes() == (
        original.read_bytes()
    )
