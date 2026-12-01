"""The PDF libraries must not log statement text at INFO or above.

pdfminer logs a content-stream operand it can't use with `%r`, and that operand can be the
text drawn on the page: a merchant or an amount. `spending/logging.py` raises its level, and
these tests parse every synthetic PDF, plus malformed ones, with the configured levels.
"""

import contextlib
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from connections.connectors.files import IMPORTERS
from connections.domain.statements import StatementError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PDFS = sorted([*FIXTURES.glob("alpian_pdf/*.pdf"), *FIXTURES.glob("robinhood_pdf/*.pdf")])
# The fixtures are uncompressed, so each piece of page text is a literal before `Tj`.
DRAWN = re.compile(rb"\(((?:[^()\\]|\\.)*)\) Tj")


def _page_text(data: bytes) -> set[str]:
    """Every string drawn on the fixture's pages that could identify a transaction.

    Short words such as a currency code are dropped, because they turn up in ordinary log
    text. A short string with a digit in it is kept, because it may be an amount like 5.0.
    """
    found = {m.decode("latin-1") for m in DRAWN.findall(data)}
    return {text for text in found if len(text) >= 4 or any(c.isdigit() for c in text)}


def _as_operand(data: bytes, text: str) -> bytes:
    """The file with `text` given to `Tc` (character spacing) instead of drawn.

    Same length, so the stream /Length and xref offsets still hold. pdfminer warns that
    the string is not a number, and quotes it.
    """
    drawn = b"(" + text.encode("latin-1") + b") Tj"
    assert drawn in data
    return data.replace(drawn, drawn[:-2] + b"Tc")


def _malformed(path: Path) -> Iterator[tuple[str, bytes, set[str]]]:
    data = path.read_bytes()
    text = _page_text(data)
    for item in sorted(text):
        yield f"{path.parent.name}/{path.name} operand {item!r}", _as_operand(data, item), text
    yield f"{path.parent.name}/{path.name} truncated", data[: len(data) // 2], text


CASES = [(f"{p.parent.name}/{p.name}", p.read_bytes(), _page_text(p.read_bytes())) for p in PDFS]
MALFORMED = [case for p in PDFS if p.name == "statement.pdf" for case in _malformed(p)]


def _parse_everything(data: bytes) -> None:
    """Detect and parse with every importer, the way an upload or the admin would."""
    for importer in IMPORTERS:
        importer.detect("statement.pdf", data)
        with contextlib.suppress(StatementError):
            importer.parse(data)


def _leaks(records: list[logging.LogRecord], text: set[str]) -> list[str]:
    return [
        f"{r.name} {r.levelname}: {r.getMessage()}"
        for r in records
        if r.levelno >= logging.INFO and any(t in r.getMessage() for t in text)
    ]


def test_the_fixtures_draw_merchants_and_amounts() -> None:
    texts = set().union(*(text for _, _, text in CASES))
    assert {"A. Example", "B. Example", "150.00", "$1,234.56"} <= texts


def test_short_amounts_are_checked_but_short_words_are_not() -> None:
    """A short amount still belongs to a transaction. A short word like GBP is ordinary log text."""
    data = b"BT (5.0) Tj (\xa35) Tj (GBP) Tj (Cafe) Tj ET"
    assert _page_text(data) == {"5.0", "\N{POUND SIGN}5", "Cafe"}


@pytest.mark.parametrize(
    ("name", "data", "text"), [pytest.param(*case, id=case[0]) for case in CASES + MALFORMED]
)
def test_parsing_a_pdf_logs_no_page_text(
    caplog: pytest.LogCaptureFixture, name: str, data: bytes, text: set[str]
) -> None:
    with caplog.at_level(logging.INFO):
        _parse_everything(data)
    assert _leaks(caplog.records, text) == [], name


def test_without_the_config_a_malformed_pdf_would_log_a_merchant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shows the malformed cases above reach a logging call that quotes page text."""
    data = (FIXTURES / "alpian_pdf" / "statement.pdf").read_bytes()
    pdfminer = logging.getLogger("pdfminer")
    level = pdfminer.level
    pdfminer.setLevel(logging.NOTSET)
    try:
        with caplog.at_level(logging.INFO):
            _parse_everything(_as_operand(data, "A. Example"))
    finally:
        pdfminer.setLevel(level)
    assert any("A. Example" in leak for leak in _leaks(caplog.records, {"A. Example"}))
