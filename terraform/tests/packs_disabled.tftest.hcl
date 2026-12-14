mock_provider "google" {}
mock_provider "google-beta" {}

run "packs_disabled" {
  command = plan
  variables {
    docs_accounts_ready = true
    service_images = {
      iyi-ingest        = "example.test/ingest:old"
      iyi-sum-sequencer = "example.test/sequencer:old"
    }
  }
  assert {
    condition = (
      length(google_sql_database.packs) == 0 &&
      length(google_cloud_scheduler_job.packs_catalog) == 0 &&
      !contains(keys(google_cloud_run_v2_job.jobs), "iyi-packs-catalog") &&
      !contains(keys(data.google_service_account.runtime), "iyi-packs-catalog") &&
      !contains(keys(google_project_service.iyi), "cloudscheduler.googleapis.com") &&
      !contains(keys(local.service_database), "iyi-packs") &&
      local.job_definitions["iyi-ingest"].timeout == null &&
      local.job_definitions["iyi-ingest"].max_retries == null &&
      local.job_definitions["iyi-sum-sequencer"].timeout == null &&
      local.job_definitions["iyi-sum-sequencer"].max_retries == null
    )
    error_message = "Disabled packs must add no resources or change existing job settings."
  }
}
