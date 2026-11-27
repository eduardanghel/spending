from django.contrib import admin
from django.urls import path

from spending.health import health

urlpatterns = [
    path("health", health),
    path("admin/", admin.site.urls),
]
