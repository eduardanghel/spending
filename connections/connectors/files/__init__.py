"""Statement-file importers, one module per file format."""

from connections.connectors.files.alpian_pdf import ALPIAN_PDF_IMPORTER
from connections.connectors.files.base import FileImporter
from connections.connectors.files.mt940 import MT940_IMPORTER
from connections.connectors.files.robinhood_pdf import ROBINHOOD_PDF_IMPORTER
from connections.connectors.files.swisscard_csv import SWISSCARD_CSV_IMPORTER
from connections.connectors.files.ubs_card_csv import UBS_CARD_CSV_IMPORTER
from connections.domain.statements import StatementError

IMPORTERS: tuple[FileImporter, ...] = (
    MT940_IMPORTER,
    UBS_CARD_CSV_IMPORTER,
    SWISSCARD_CSV_IMPORTER,
    ALPIAN_PDF_IMPORTER,
    ROBINHOOD_PDF_IMPORTER,
)


def importer_for(filename: str, data: bytes) -> FileImporter:
    """The one importer that recognises the file. Each `detect` sees the whole file (the
    caller caps its size), since a PDF can't be recognised from its first bytes."""
    matches = [importer for importer in IMPORTERS if importer.detect(filename, data)]
    if not matches:
        raise StatementError("unknown_format")
    if len(matches) > 1:
        raise StatementError("ambiguous_format")
    return matches[0]


def importer_named(format: str) -> FileImporter:
    """The importer that wrote `format` into a raw record. Raises `KeyError`."""
    for importer in IMPORTERS:
        if importer.format == format:
            return importer
    raise KeyError(format)


__all__ = ["IMPORTERS", "FileImporter", "importer_for", "importer_named"]
