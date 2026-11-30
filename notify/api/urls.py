from django.urls import URLPattern, path

from notify.api import views

urlpatterns: list[URLPattern] = [path("devices", views.DevicesView.as_view())]
