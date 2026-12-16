mock_provider "google" {
  mock_data "google_service_account" {
    defaults = { email = "iyi-docs@iyi-lang.iam.gserviceaccount.com" }
  }
}
mock_provider "google-beta" {}

variables {
  docs_accounts_ready = true
  docs_pipeline_ready = true
  service_images      = { iyi-docs = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs:000000000000-000000000000" }
}

run "docs_ready_first_plan" {
  command = plan

  assert {
    condition     = !contains([for env in google_cloud_run_v2_service.services["iyi-docs"].template[0].containers[0].env : env.name], "PUBLIC_BASE_URL")
    error_message = "Private Docs must not depend on its unreleased Hosting URL."
  }
}
