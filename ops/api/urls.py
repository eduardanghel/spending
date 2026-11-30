from django.urls import URLPattern, path

from ops.api import views

urlpatterns: list[URLPattern] = [path("sync", views.SyncView.as_view())]
