from django.urls import URLPattern, path

from connections.api import views

urlpatterns: list[URLPattern] = [path("connections", views.ConnectionsView.as_view())]
