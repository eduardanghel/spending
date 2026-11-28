from django.contrib import admin

from ops.models import JobRun


@admin.register(JobRun)
class JobRunAdmin(admin.ModelAdmin[JobRun]):
    list_display = ("name", "trigger", "status", "started_at", "finished_at")
    list_filter = ("name", "trigger", "status")
