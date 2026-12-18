resource "google_cloud_scheduler_job" "docs_tick" {
  count            = local.docs_pipeline_enabled ? 1 : 0
  project          = var.project_id
  region           = var.region
  name             = "iyi-docs-tick"
  schedule         = "* * * * *"
  time_zone        = "Etc/UTC"
  paused           = local.docs_config.pipeline == "off"
  attempt_deadline = "1800s"

  retry_config {
    retry_count = 0
  }
  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.docs_worker_b[0].uri}/tick"
    oidc_token {
      service_account_email = data.google_service_account.docs_pipeline["iyi-docs-worker"].email
      audience              = google_cloud_run_v2_service.docs_worker_b[0].uri
    }
  }
  depends_on = [
    google_project_service.iyi["cloudscheduler.googleapis.com"],
    google_cloud_run_v2_service_iam_member.docs_pipeline_invoker,
  ]
}
