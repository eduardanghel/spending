from django.urls import URLPattern, path

from insights.api import views

urlpatterns: list[URLPattern] = [
    path("summary", views.SummaryView.as_view()),
    path("review", views.ReviewView.as_view()),
    path("review/<str:item_id>/resolve", views.ReviewResolveView.as_view()),
    path("budgets", views.BudgetsView.as_view()),
    path("net-worth", views.NetWorthView.as_view()),
    path("debts", views.DebtsView.as_view()),
    path("subscriptions", views.SubscriptionsView.as_view()),
    path("subscriptions/<int:pk>", views.SubscriptionView.as_view()),
    path("valuations", views.ValuationsView.as_view()),
    path("widget", views.WidgetView.as_view()),
    path("spending", views.SpendingView.as_view()),
]
