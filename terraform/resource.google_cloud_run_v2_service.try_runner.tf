resource "google_cloud_run_v2_service" "try_runner" {
  for_each = {
    for name, image in var.service_images : name => image
    if var.try_accounts_ready && name == "iyi-try-runner" && length(trimspace(image)) > 0
  }

  project  = var.project_id
  name     = each.key
  location = var.region
  # The front reaches the run.app URL without VPC egress. Internal-only ingress
  # would reject that path; IAM authentication is the invocation boundary.
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = false
  deletion_protection  = false

  scaling {
    min_instance_count = 0
    max_instance_count = 1
  }

  template {
    service_account                  = data.google_service_account.runtime["iyi-try-runner"].email
    timeout                          = "30s"
    max_instance_request_concurrency = 1
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN1"

    scaling {
      max_instance_count = 1
    }

    containers {
      image = each.value

      ports {
        container_port = 9292
      }

      env {
        name  = "TRY_SANDBOX"
        value = "cloudrun"
      }

      env {
        name  = "IYI_RELEASE_EPOCH"
        value = "1"
      }

      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      volume_mounts {
        name       = "scratch"
        mount_path = "/scratch"
      }

      startup_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 1
        period_seconds        = 1
        failure_threshold     = 60
        http_get {
          path = "/health"
          port = 9292
        }
      }
    }

    volumes {
      name = "scratch"
      empty_dir {
        medium     = "MEMORY"
        size_limit = "512Mi"
      }
    }
  }

  depends_on = [google_project_service.iyi["run.googleapis.com"]]
}
