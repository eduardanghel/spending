from django.contrib import admin

from ops.models import JobRun, SyncRequest


@admin.register(JobRun)
class JobRunAdmin(admin.ModelAdmin[JobRun]):
    list_display = ("name", "trigger", "status", "started_at", "finished_at")
    list_filter = ("name", "trigger", "status")


@admin.register(SyncRequest)
class SyncRequestAdmin(admin.ModelAdmin[SyncRequest]):
    list_display = ("requested_at", "status", "execution")
    list_filter = ("status",)
