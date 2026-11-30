from django.urls import URLPattern, path

from ledger.api import views

urlpatterns: list[URLPattern] = [
    path("transactions", views.TransactionsView.as_view()),
    path("transactions/<int:pk>", views.TransactionView.as_view()),
    path("trips", views.TripsView.as_view()),
    path("trips/<int:pk>", views.TripView.as_view()),
]
