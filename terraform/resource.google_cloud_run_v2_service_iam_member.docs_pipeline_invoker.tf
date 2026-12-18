locals {
  docs_pipeline_invokers = local.docs_pipeline_enabled ? {
    "builder-worker"   = { service = "iyi-docs-builder-c", member = "serviceAccount:${data.google_service_account.docs_pipeline["iyi-docs-worker"].email}" }
    "builder-deployer" = { service = "iyi-docs-builder-c", member = "serviceAccount:iyi-deployer@${var.project_id}.iam.gserviceaccount.com" }
    "worker-worker"    = { service = "iyi-docs-worker-b", member = "serviceAccount:${data.google_service_account.docs_pipeline["iyi-docs-worker"].email}" }
    "worker-deployer"  = { service = "iyi-docs-worker-b", member = "serviceAccount:iyi-deployer@${var.project_id}.iam.gserviceaccount.com" }
  } : {}
}

resource "google_cloud_run_v2_service_iam_member" "docs_pipeline_invoker" {
  for_each   = local.docs_pipeline_invokers
  project    = var.project_id
  location   = var.region
  name       = each.value.service
  role       = "roles/run.invoker"
  member     = each.value.member
  depends_on = [google_cloud_run_v2_service.docs_builder_c, google_cloud_run_v2_service.docs_worker_b]
}
