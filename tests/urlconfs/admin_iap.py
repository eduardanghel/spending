from spending.urls import build_urlpatterns

AUD = "/projects/123/locations/europe-west2/services/admin"
urlpatterns = build_urlpatterns("admin", iap_audience=AUD)
