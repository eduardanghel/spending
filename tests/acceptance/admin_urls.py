"""The admin service's routes, for acceptance tests that post through the admin in-process.

The acceptance job runs as `SERVICE_ROLE=job`, which serves no pages. IAP is left out:
the tests sign in a temporary staff user themselves, and nothing here is reachable over HTTP.
"""

from spending.urls import build_urlpatterns

urlpatterns = build_urlpatterns("admin", iap_audience="")
