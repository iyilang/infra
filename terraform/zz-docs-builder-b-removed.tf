# The never-ready private builder-b stays in Cloud Run, unmanaged.
removed {
  from = google_cloud_run_v2_service.docs_builder_staged
  lifecycle {
    destroy = false
  }
}
