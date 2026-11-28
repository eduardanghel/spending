from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from ledger.pipeline import StageContext
from ops import stages
from ops.models import JobRun
from ops.services import run_job


class Command(BaseCommand):
    help = "Run the sync stages in order and record a JobRun. Exits 1 if any stage fails."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--stage", help="run only the stage with this name")
        parser.add_argument("--since", type=date.fromisoformat, help="YYYY-MM-DD")
        parser.add_argument(
            "--until",
            type=date.fromisoformat,
            help=(
                "YYYY-MM-DD. Ingest always reads up to today. This bounds the stages "
                "after it and does not limit fetching."
            ),
        )
        parser.add_argument(
            "--lock-wait",
            type=float,
            default=0,
            metavar="SECONDS",
            help="wait this long for another run to finish instead of skipping",
        )
        parser.add_argument(
            "--trigger", choices=JobRun.Trigger.values, default=JobRun.Trigger.MANUAL.value
        )

    def handle(self, *args: Any, **options: Any) -> None:
        selected = list(stages.SYNC_STAGES)
        name = options["stage"]
        if name is not None:
            selected = [s for s in selected if s.name == name]
            if not selected:
                valid = ", ".join(s.name for s in stages.SYNC_STAGES)
                raise CommandError(f"unknown stage {name}; valid: {valid}", returncode=2)
        run = run_job(
            JobRun.Name.SYNC.value,
            selected,
            StageContext(since=options["since"], until=options["until"]),
            options["trigger"],
            lock_wait=options["lock_wait"],
        )
        if run.status == JobRun.Status.FAILED:
            raise CommandError("sync failed", returncode=1)
