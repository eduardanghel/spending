from django.urls import URLPattern, path

from ledger.api import imports, views

urlpatterns: list[URLPattern] = [
    path("imports", imports.ImportView.as_view()),
    path("transactions", views.TransactionsView.as_view()),
    path("transactions/<int:pk>", views.TransactionView.as_view()),
    path("trips", views.TripsView.as_view()),
    path("trips/<int:pk>", views.TripView.as_view()),
]
