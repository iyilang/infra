mock_provider "google" {
  mock_data "google_service_account" {
    defaults = { email = "runtime@iyi-lang.iam.gserviceaccount.com" }
  }
  mock_data "google_storage_bucket" {
    defaults = { name = "iyi-iyi-lang-docs-objects" }
  }
}
mock_provider "google-beta" {}

variables {
  docs_accounts_ready = true
  docs_pipeline_ready = true
  service_images = {
    iyi-docs-builder = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs-pipeline:test"
    iyi-docs-worker  = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs-pipeline:test"
  }
}

run "requires_bootstrap" {
  command = plan
  variables {
    docs_pipeline_ready = false
  }
  assert {
    condition     = length(google_cloud_run_v2_service.docs_builder_c) == 0 && length(google_cloud_run_v2_service.docs_worker) == 0 && length(google_cloud_scheduler_job.docs_tick) == 0
    error_message = "The short rollout form must not require pipeline bootstrap or create pipeline resources."
  }
}

run "pipeline_off_with_bootstrap" {
  command = plan
  override_data {
    target = data.google_service_account.docs_pipeline["iyi-docs-worker"]
    values = { email = "iyi-docs-worker@iyi-lang.iam.gserviceaccount.com" }
  }
  override_data {
    target = data.google_service_account.docs_pipeline["iyi-docs-builder"]
    values = { email = "iyi-docs-builder@iyi-lang.iam.gserviceaccount.com" }
  }
  assert {
    condition = (
      google_cloud_run_v2_service.docs_builder_c[0].template[0].execution_environment == "EXECUTION_ENVIRONMENT_GEN1" &&
      google_cloud_run_v2_service.docs_builder_c[0].template[0].max_instance_request_concurrency == 1 &&
      google_cloud_run_v2_service.docs_builder_c[0].template[0].timeout == "1000s" &&
      google_cloud_run_v2_service.docs_builder_c[0].template[0].containers[0].startup_probe[0].http_get[0].path == "/live" &&
      google_cloud_run_v2_service.docs_builder_c[0].scaling[0].max_instance_count == 2 &&
      google_cloud_run_v2_service.docs_builder_c[0].invoker_iam_disabled == false
    )
    error_message = "The confined builder must enforce its request, instance and IAM limits."
  }
  assert {
    condition = (
      google_cloud_run_v2_service.docs_worker[0].template[0].execution_environment == "EXECUTION_ENVIRONMENT_GEN2" &&
      google_cloud_run_v2_service.docs_worker[0].template[0].max_instance_request_concurrency == 2 &&
      google_cloud_run_v2_service.docs_worker[0].template[0].timeout == "1800s" &&
      google_cloud_run_v2_service.docs_worker[0].template[0].containers[0].startup_probe[0].http_get[0].path == "/health" &&
      google_cloud_run_v2_service.docs_worker[0].scaling[0].max_instance_count == 1 &&
      google_cloud_run_v2_service.docs_worker[0].invoker_iam_disabled == false
    )
    error_message = "The worker must enforce its request, instance and IAM limits."
  }
  assert {
    condition = (
      length(google_cloud_run_v2_service_iam_member.docs_pipeline_invoker) == 4 &&
      google_cloud_scheduler_job.docs_tick[0].schedule == "* * * * *" &&
      google_cloud_scheduler_job.docs_tick[0].paused == true &&
      google_cloud_scheduler_job.docs_tick[0].retry_config[0].retry_count == 0
    )
    error_message = "Only the four intended invoker grants and the paused tick are allowed."
  }
}
