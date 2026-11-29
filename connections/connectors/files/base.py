"""The contract every statement-file importer implements (architecture §6)."""

from typing import Protocol

from connections.domain.statements import Statement


class FileImporter(Protocol):
    format: str  # stored in the raw record, and how normalise finds the importer again

    def detect(self, filename: str, head: bytes) -> bool:
        """True when the file looks like this format. Cheap, and never raises."""
        ...

    def parse(self, data: bytes) -> Statement:
        """The whole file as pure data. Deterministic. Raises `StatementError` only."""
        ...
