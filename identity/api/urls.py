from django.urls import URLPattern, path

from identity.api import views

urlpatterns: list[URLPattern] = [
    path("apple", views.AppleSignInView.as_view()),
    path("refresh", views.RefreshView.as_view()),
    path("logout", views.LogoutView.as_view()),
    path("me", views.MeView.as_view()),
]
