from datetime import datetime
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from connections.domain.statements import StatementError
from ledger.services.imports import import_statement


class Command(BaseCommand):
    help = (
        "Import a statement file into the ledger and print its counts. "
        "Exits 1 with the reason if the file is refused."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("path", type=Path)
        home = parser.add_mutually_exclusive_group()
        home.add_argument(
            "--connection", type=int, help="file-import connection for accounts not seen before"
        )
        home.add_argument(
            "--institution",
            default="",
            help="create a file-import institution with this name for accounts not seen before",
        )
        parser.add_argument(
            "--now",
            type=datetime.fromisoformat,
            help="ISO time to record as the import time (default: now)",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        path: Path = options["path"]
        now: datetime | None = options["now"]
        if now is not None and timezone.is_naive(now):
            now = timezone.make_aware(now)  # in settings.TIME_ZONE
        try:
            result = import_statement(
                filename=path.name,
                data=path.read_bytes(),
                connection_id=options["connection"],
                new_institution=options["institution"],
                now=now,
            )
        except StatementError as exc:
            raise CommandError(f"refused: {exc.code}", returncode=1) from None
        lines = [
            f"format={result.format}",
            f"connection={result.connection_id}",
            f"record={result.record_id}",
            f"already_imported={result.already_imported}",
            f"normalised={result.normalised}",
            *(f"{name}={value}" for name, value in sorted(result.counts.items())),
        ]
        self.stdout.write("\n".join(lines))
