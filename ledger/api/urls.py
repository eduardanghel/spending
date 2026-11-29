from django.urls import URLPattern, path

from ledger.api import views

urlpatterns: list[URLPattern] = [path("transactions", views.TransactionsView.as_view())]
