mock_provider "google" {
  mock_data "google_service_account" {
    defaults = { email = "other-runtime@iyi-lang.iam.gserviceaccount.com" }
  }
}
mock_provider "google-beta" {}

variables {
  try_accounts_ready  = true
  docs_accounts_ready = true
  service_images = {
    iyi-try        = "us-central1-docker.pkg.dev/iyi-lang/iyi/try:test"
    iyi-try-runner = "us-central1-docker.pkg.dev/iyi-lang/iyi/try-runner:test"
    iyi-guides     = "us-central1-docker.pkg.dev/iyi-lang/iyi/guides:test"
    iyi-packs      = "us-central1-docker.pkg.dev/iyi-lang/iyi/packs:test"
  }
}

run "release_resources" {
  command = plan

  assert {
    condition     = var.docs_accounts_ready
    error_message = "The Try release fixture must use ready Docs accounts."
  }

  override_data {
    target = data.google_service_account.runtime["iyi-try"]
    values = { email = "iyi-try@iyi-lang.iam.gserviceaccount.com" }
  }

  override_data {
    target = data.google_service_account.runtime["iyi-guides"]
    values = { email = "iyi-guides@iyi-lang.iam.gserviceaccount.com" }
  }
  override_data {
    target = data.google_service_account.runtime["iyi-try-runner"]
    values = { email = "iyi-try-runner@iyi-lang.iam.gserviceaccount.com" }
  }

  assert {
    condition = (
      google_cloud_run_v2_service.try_proof["iyi-try-proof"].name == "iyi-try-proof" &&
      google_cloud_run_v2_service.try_proof["iyi-try-proof"].ingress == "INGRESS_TRAFFIC_ALL" &&
      google_cloud_run_v2_service.try_proof["iyi-try-proof"].invoker_iam_disabled == false &&
      one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].scaling).min_instance_count == 0 &&
      one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].scaling).max_instance_count == 1
    )
    error_message = "The proof service must enforce invocation IAM and scale from zero to one."
  }

  assert {
    condition = (
      one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).service_account == "iyi-try@iyi-lang.iam.gserviceaccount.com" &&
      one(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).scaling).max_instance_count == 1 &&
      one(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).containers).image == var.service_images["iyi-try"] &&
      one([for env in one(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).containers).env : env.value if env.name == "RUNNER_URL"]) == "" &&
      length(one([for env in one(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).containers).env : env.value_source if env.name == "RUNNER_URL"])) == 0
    )
    error_message = "The initial proof revision must use the Try account and image, max one instance, and an empty runner URL."
  }

  assert {
    condition = (
      google_cloud_run_v2_service_iam_member.try_proof_service_invoker["iyi-try-proof"].role == "roles/run.invoker" &&
      google_cloud_run_v2_service_iam_member.try_proof_service_invoker["iyi-try-proof"].member == "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com" &&
      google_cloud_run_v2_service_iam_member.try_proof_service_invoker["iyi-try-proof"].name == "iyi-try-proof"
    )
    error_message = "Only the deployer must receive the proof service's invoker grant."
  }

  assert {
    condition = (
      one(one(google_cloud_run_v2_service.try_runner["iyi-try-runner"].template).scaling).max_instance_count == 1 &&
      one(one(google_cloud_run_v2_service.services["iyi-try"].template).scaling).max_instance_count == 1 &&
      one(one(google_cloud_run_v2_service.services["iyi-guides"].template).scaling).max_instance_count == 2 &&
      length(one(google_cloud_run_v2_service.services["iyi-packs"].template).scaling) == 0
    )
    error_message = "Tagged Try, runner and Guides revisions must keep their own caps without changing other services."
  }
}

run "accounts_disabled" {
  command = plan
  variables {
    try_accounts_ready = false
  }
  assert {
    condition     = length(google_cloud_run_v2_service.try_proof) == 0 && length(google_cloud_run_v2_service_iam_member.try_proof_service_invoker) == 0
    error_message = "The proof service and grant must not exist before the Try accounts are ready."
  }
}

run "try_image_missing" {
  command = plan
  variables {
    service_images = { iyi-try-runner = "us-central1-docker.pkg.dev/iyi-lang/iyi/try-runner:test" }
  }
  assert {
    condition     = length(google_cloud_run_v2_service.try_proof) == 0
    error_message = "The proof service must wait for a Try image."
  }
}

run "runner_image_missing" {
  command = plan
  variables {
    service_images = {}
  }
  assert {
    condition     = length(google_cloud_run_v2_service.try_proof) == 0
    error_message = "The proof service must wait for a runner image."
  }
}

run "front_requested_without_runner" {
  command = plan
  variables {
    service_images = { iyi-try = "us-central1-docker.pkg.dev/iyi-lang/iyi/try:test" }
  }
  assert {
    condition = (
      length(google_cloud_run_v2_service.try_proof) == 0 &&
      one([for env in one(one(google_cloud_run_v2_service.services["iyi-try"].template).containers).env : env.value if env.name == "RUNNER_URL"]) == ""
    )
    error_message = "A missing runner must not create the proof service; the plan guard must reject the empty front runner URL."
  }
}

run "blank_try_image" {
  command = plan
  variables {
    service_images = {
      iyi-try        = " "
      iyi-try-runner = "us-central1-docker.pkg.dev/iyi-lang/iyi/try-runner:test"
    }
  }
  assert {
    condition     = length(google_cloud_run_v2_service.try_proof) == 0
    error_message = "A blank Try image must not create the proof service."
  }
}

run "blank_runner_image" {
  command = plan
  variables {
    service_images = {
      iyi-try        = "us-central1-docker.pkg.dev/iyi-lang/iyi/try:test"
      iyi-try-runner = " "
    }
  }
  assert {
    condition     = length(google_cloud_run_v2_service.try_proof) == 0
    error_message = "A blank runner image must not create the proof service."
  }
}

run "seed_proof_driver_state" {
  command   = apply
  state_key = "proof-driver"

  module {
    source = "./tests/fixtures/try_proof_driver"
  }
}

run "proof_driver_state_preserved" {
  command   = plan
  state_key = "proof-driver"

  override_data {
    target = data.google_service_account.runtime["iyi-try"]
    values = { email = "iyi-try@iyi-lang.iam.gserviceaccount.com" }
  }

  assert {
    condition = (
      one(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).containers).image == "us-central1-docker.pkg.dev/iyi-lang/iyi/try:previous" &&
      one([for env in one(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].template).containers).env : env.value if env.name == "RUNNER_URL"]) == "https://driver.example" &&
      try(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].traffic).revision, "") == "iyi-try-proof-00001" &&
      try(one(google_cloud_run_v2_service.try_proof["iyi-try-proof"].traffic).tag, "") == "driver"
    )
    error_message = "Terraform must preserve the proof driver's template and traffic."
  }

  assert {
    condition     = google_cloud_run_v2_service.try_proof["iyi-try-proof"].invoker_iam_disabled == false
    error_message = "The plan must correct invoker IAM enforcement drift."
  }
}
