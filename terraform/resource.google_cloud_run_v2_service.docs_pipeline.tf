data "google_service_account" "docs_pipeline" {
  for_each   = var.docs_pipeline_ready ? toset(["iyi-docs-builder", "iyi-docs-worker"]) : toset([])
  project    = var.project_id
  account_id = each.key
}

# Staged under a different address while the never-ready service is forgotten.
# Re-adopt the existing service and restore the original address before enabling.
resource "google_cloud_run_v2_service" "docs_builder_staged" {
  count                = local.docs_pipeline_enabled ? 1 : 0
  project              = var.project_id
  name                 = "iyi-docs-builder"
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = false
  deletion_protection  = false

  scaling {
    min_instance_count = 0
    max_instance_count = 2
  }

  template {
    service_account                  = data.google_service_account.docs_pipeline["iyi-docs-builder"].email
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN1"
    max_instance_request_concurrency = 1
    timeout                          = "1000s"
    scaling {
      max_instance_count = 2
    }
    containers {
      image = var.service_images["iyi-docs-builder"]
      args  = ["builder"]
      ports {
        container_port = 8080
      }
      env {
        name  = "DOCS_BUILD_DEADLINE"
        value = "900"
      }
      resources {
        limits            = { cpu = "2", memory = "4Gi" }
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
        failure_threshold     = 120
        http_get {
          path = "/health"
          port = 8080
        }
      }
    }
    volumes {
      name = "scratch"
      empty_dir {
        medium     = "MEMORY"
        size_limit = "1536Mi"
      }
    }
  }
  depends_on = [google_project_service.iyi["run.googleapis.com"]]
}

resource "google_cloud_run_v2_service" "docs_worker" {
  count                = local.docs_pipeline_enabled ? 1 : 0
  project              = var.project_id
  name                 = "iyi-docs-worker"
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = false
  deletion_protection  = false

  scaling {
    min_instance_count = 0
    max_instance_count = 1
  }

  template {
    service_account                  = data.google_service_account.docs_pipeline["iyi-docs-worker"].email
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    max_instance_request_concurrency = 2
    timeout                          = "1800s"
    scaling {
      max_instance_count = 1
    }
    containers {
      image = var.service_images["iyi-docs-worker"]
      args  = ["worker"]
      ports {
        container_port = 8080
      }
      dynamic "env" {
        for_each = {
          DOCS_BUCKET                 = data.google_storage_bucket.objects["docs"].name
          DOCS_REQUESTS               = local.docs_config.on_demand ? "1" : "0"
          DOCS_BUILDER_CONCURRENCY    = "2"
          DOCS_BUDGET_TOTAL_SECONDS   = "28800"
          DOCS_BUDGET_REQUEST_SECONDS = "14400"
          DOCS_BUDGET_OWNER_SECONDS   = "7200"
          DOCS_PIN_GENERATION         = var.docs_pin_generation
        }
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name  = "DOCS_BUILDER_URL"
        value = google_cloud_run_v2_service.docs_builder_staged[0].uri
      }
      env {
        name = "DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = "iyi-docs-worker-database-url"
            version = "latest"
          }
        }
      }
      resources {
        limits   = { cpu = "1", memory = "2Gi" }
        cpu_idle = true
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      volume_mounts {
        name       = "docs-store"
        mount_path = "/docs-store"
      }
      startup_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 1
        period_seconds        = 10
        failure_threshold     = 12
        http_get {
          path = "/health"
          port = 8080
        }
      }
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = ["${var.project_id}:${var.region}:iyi-newsletter"]
      }
    }
    volumes {
      name = "docs-store"
      gcs {
        bucket        = data.google_storage_bucket.objects["docs"].name
        read_only     = true
        mount_options = ["metadata-cache-ttl-secs=10"]
      }
    }
  }
  depends_on = [google_project_service.iyi["run.googleapis.com"]]
}
