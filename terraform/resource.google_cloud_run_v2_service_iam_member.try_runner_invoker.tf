resource "google_cloud_run_v2_service_iam_member" "try_runner_invoker" {
  for_each = google_cloud_run_v2_service.try_runner
  project  = var.project_id
  location = var.region
  name     = each.value.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${data.google_service_account.runtime["iyi-try"].email}"
}
