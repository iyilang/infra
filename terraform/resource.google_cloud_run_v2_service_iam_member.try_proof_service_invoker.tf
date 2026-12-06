# This is the only declared direct invoker. Project Owner, Editor, and Cloud Run
# Service Agent roles may also invoke through inherited permissions. The dormant
# rollout classifier checks the exact direct policy before selecting that path.
resource "google_cloud_run_v2_service_iam_member" "try_proof_service_invoker" {
  for_each = google_cloud_run_v2_service.try_proof
  project  = var.project_id
  location = var.region
  name     = each.value.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:iyi-deployer@${var.project_id}.iam.gserviceaccount.com"
}
