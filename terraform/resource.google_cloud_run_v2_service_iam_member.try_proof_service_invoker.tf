resource "google_cloud_run_v2_service_iam_member" "try_proof_service_invoker" {
  for_each = google_cloud_run_v2_service.try_proof
  project  = var.project_id
  location = var.region
  name     = each.value.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:iyi-deployer@${var.project_id}.iam.gserviceaccount.com"
}
