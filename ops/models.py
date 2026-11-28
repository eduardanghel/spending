"""Operational records: one row per sync or daily run."""

from django.db import models
from django.utils import timezone


class JobRun(models.Model):
    """One run of a job. `stages` holds a per-stage outcome list, appended as the run goes."""

    class Name(models.TextChoices):
        SYNC = "sync", "Sync"
        DAILY = "daily", "Daily"

    class Trigger(models.TextChoices):
        SCHEDULER = "scheduler", "Scheduler"
        MANUAL = "manual", "Manual"
        ACCEPTANCE = "acceptance", "Acceptance"

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        OK = "ok", "OK"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    name = models.CharField(max_length=20, choices=Name.choices)
    trigger = models.CharField(max_length=20, choices=Trigger.choices)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RUNNING)
    stages = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["name", "-started_at"], name="jobrun_name_started_idx")]

    def __str__(self) -> str:
        return f"{self.name} {self.started_at:%Y-%m-%d %H:%M} {self.status}"
