terraform {
  required_providers {
    google = {
      source = "hashicorp/google"
    }
  }
}

resource "google_cloud_run_v2_service" "try_proof" {
  for_each = { "iyi-try-proof" = true }

  project              = "iyi-lang"
  name                 = each.key
  location             = "us-central1"
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true
  deletion_protection  = false

  scaling {
    min_instance_count = 0
    max_instance_count = 1
  }

  template {
    service_account = "iyi-try@iyi-lang.iam.gserviceaccount.com"
    timeout         = "60s"

    scaling {
      max_instance_count = 1
    }

    containers {
      image = "us-central1-docker.pkg.dev/iyi-lang/iyi/try:previous"

      env {
        name  = "RUNNER_URL"
        value = "https://driver.example"
      }
    }
  }

  traffic {
    type     = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
    revision = "iyi-try-proof-00001"
    percent  = 100
    tag      = "driver"
  }
}
