from django.urls import URLPattern, path

from insights.api import views

urlpatterns: list[URLPattern] = [
    path("summary", views.SummaryView.as_view()),
    path("widget", views.WidgetView.as_view()),
]
