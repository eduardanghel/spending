from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from ledger.pipeline import StageContext
from ops import stages
from ops.models import JobRun
from ops.services import run_job


class Command(BaseCommand):
    help = "Run the daily tasks and record a JobRun. Exits 1 if any task fails."

    def add_arguments(self, parser: CommandParser) -> None:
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
        run = run_job(
            JobRun.Name.DAILY.value,
            list(stages.DAILY_TASKS),
            StageContext(),
            options["trigger"],
            lock_wait=options["lock_wait"],
        )
        if run.status == JobRun.Status.FAILED:
            raise CommandError("daily failed", returncode=1)
