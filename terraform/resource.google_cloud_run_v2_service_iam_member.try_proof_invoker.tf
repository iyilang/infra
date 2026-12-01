resource "google_cloud_run_v2_service_iam_member" "try_proof_invoker" {
  for_each = {
    for name, service in google_cloud_run_v2_service.services : name => service
    if contains(["iyi-try", "iyi-guides"], name)
  }
  project  = var.project_id
  location = var.region
  name     = each.value.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:iyi-deployer@${var.project_id}.iam.gserviceaccount.com"
}
