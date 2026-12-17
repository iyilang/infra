removed {
  from = google_cloud_run_v2_service.docs_builder
  lifecycle {
    destroy = false
  }
}
