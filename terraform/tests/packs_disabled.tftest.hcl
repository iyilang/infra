mock_provider "google" {}
mock_provider "google-beta" {}

run "packs_disabled" {
  command = plan
  variables {
    docs_accounts_ready = true
    docs_pipeline_ready = true
    service_images = {
      iyi-ingest        = "example.test/ingest:old"
      iyi-sum-sequencer = "example.test/sequencer:old"
      iyi-packs-catalog = "example.test/packs-catalog:approved"
    }
  }
  assert {
    condition = (
      length(google_sql_database.packs) == (local.packs_config.database_provision ? 1 : 0) &&
      length(google_cloud_scheduler_job.packs_catalog) == (local.packs_config.database_provision ? 1 : 0) &&
      contains(keys(google_cloud_run_v2_job.jobs), "iyi-packs-catalog") == local.packs_config.database_provision &&
      contains(keys(data.google_service_account.runtime), "iyi-packs-catalog") == local.packs_config.database_provision &&
      contains(keys(google_project_service.iyi), "cloudscheduler.googleapis.com") == local.packs_config.database_provision &&
      contains(keys(local.service_database), "iyi-packs") == local.packs_config.database_ready &&
      local.job_definitions["iyi-ingest"].timeout == null &&
      local.job_definitions["iyi-ingest"].max_retries == null &&
      local.job_definitions["iyi-sum-sequencer"].timeout == null &&
      local.job_definitions["iyi-sum-sequencer"].max_retries == null
    )
    error_message = "Packs resources must follow the provisioning flag without changing existing job settings."
  }
}
