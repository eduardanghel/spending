from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from ledger.services.copies import CopiesReport, clean_copies, find_copies


class Command(BaseCommand):
    help = (
        "Report the extra rows MT940 files normalised before #210 left in the ledger: "
        "copies of entries overlapping statements share, and rows under a shifted "
        "occurrence. With --apply, delete them, then pair transfers and link refunds "
        "again. Prints counts only."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--connection",
            type=int,
            action="append",
            default=[],
            help="only this file connection (repeatable; default: every one with MT940 files)",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="delete the rows found; without it nothing changes",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        connection_ids: list[int] = options["connection"]
        if not options["apply"]:
            self._report(find_copies(connection_ids))
            self.stdout.write("report only: nothing was removed (run with --apply to remove them)")
            return
        cleaned = clean_copies(connection_ids)
        if cleaned is None:
            raise CommandError("a sync holds the sync lock; nothing was removed, try again later")
        report, removed = cleaned
        self._report(report)
        self.stdout.write(_line("removed", removed.counts))
        self.stdout.write(_line("transfers", removed.transfers))
        self.stdout.write(_line("flow_kind", removed.flow_kind))
        self.stdout.write(_line("refunds", removed.refunds))

    def _report(self, report: CopiesReport) -> None:
        for found in report.connections:
            self.stdout.write(
                f"connection={found.connection_id} files={found.files} "
                f"copies={len(found.ids)} held={len(found.held)} unreadable={found.unreadable}"
            )
        self.stdout.write(
            f"total connections={len(report.connections)} copies={report.total} "
            f"held={report.held} unreadable={report.unreadable}"
        )
        if report.held:
            self.stdout.write(
                f"kept {report.held} copies because they carry manual edits (a pair, refund "
                "link, category or lock); resolve them by hand"
            )


def _line(name: str, counts: Any) -> str:
    """`name key=value ...`, or `name (not run)` for a stage that had nothing to do."""
    if not counts:
        return f"{name} (not run)"
    return " ".join([name, *(f"{key}={value}" for key, value in counts.items())])
