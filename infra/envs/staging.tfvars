project_id                   = "spending-stg-b7e4"
env                          = "staging"
admin_members                = ["user:gcloud@eduardanghel.io"]
banksync_requests_per_minute = 8
apple_audiences              = "com.example.acceptance"
# The URL the deploy smoke test, the acceptance job and the pipeline's workflows use.
api_extra_hosts = ["api-vlrumuabwq-nw.a.run.app"]
# The admin's older URL, which Eddie's browser uses as well as the deterministic one.
admin_extra_hosts = ["admin-vlrumuabwq-nw.a.run.app"]
# Bundle id of the iOS app. The key and team ids stay empty until M5-H1 has the key.
apns_topic = "io.eduardanghel.spending.staging"
