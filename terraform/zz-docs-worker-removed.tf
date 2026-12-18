# Forget only the failed, never-ready private worker; leave Cloud Run untouched.
removed {
  from = google_cloud_run_v2_service.docs_worker
  lifecycle {
    destroy = false
  }
}
