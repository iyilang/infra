resource "google_cloud_scheduler_job" "packs_catalog" {
  count            = contains(keys(local.enabled_jobs), "iyi-packs-catalog") ? 1 : 0
  project          = var.project_id
  region           = var.region
  name             = "iyi-packs-catalog"
  schedule         = "17 */6 * * *"
  time_zone        = "Etc/UTC"
  paused           = local.packs_config.catalog_paused
  attempt_deadline = "180s"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/iyi-packs-catalog:run"
    oauth_token {
      service_account_email = data.google_service_account.runtime["iyi-packs-catalog"].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [
    google_project_service.iyi["cloudscheduler.googleapis.com"],
    google_cloud_run_v2_job.jobs,
    google_sql_database.packs,
  ]
}
