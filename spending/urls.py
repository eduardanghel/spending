from django.contrib import admin
from django.urls import path

from spending.health import health, ready

urlpatterns = [
    path("health", health),
    path("ready", ready),
    path("admin/", admin.site.urls),
]
