resource "google_cloud_run_v2_service" "services" {
  for_each             = local.enabled_services
  project              = var.project_id
  name                 = each.key
  location             = var.region
  ingress              = each.value.ingress
  invoker_iam_disabled = each.key == "iyi-docs" ? local.docs_public : !contains(["iyi-try", "iyi-guides"], each.key)
  deletion_protection  = false

  scaling {
    min_instance_count = 0
    max_instance_count = each.value.max_instances
  }

  dynamic "traffic" {
    for_each = each.key == "iyi-docs" ? [1] : []
    content {
      type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
      percent = 100
    }
  }

  template {
    # The baked renderer was measured at 20 concurrent requests; do not use the higher Cloud Run default.
    service_account                  = data.google_service_account.runtime[each.value.account].email
    max_instance_request_concurrency = each.key == "iyi-docs" ? 20 : null
    execution_environment            = each.key == "iyi-docs" && local.docs_config.pipeline == "on" ? "EXECUTION_ENVIRONMENT_GEN2" : null
    timeout                          = "60s"

    dynamic "scaling" {
      for_each = contains(["iyi-try", "iyi-guides"], each.key) ? [1] : []
      content {
        max_instance_count = each.value.max_instances
      }
    }

    dynamic "volumes" {
      for_each = contains(keys(local.service_database), each.key) ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [local.service_database[each.key].connection_name]
        }
      }
    }

    dynamic "volumes" {
      for_each = each.key == "iyi-docs" && local.docs_config.pipeline == "on" ? [1] : []
      content {
        name = "docs-store"
        gcs {
          bucket        = data.google_storage_bucket.objects["docs"].name
          read_only     = true
          mount_options = ["metadata-cache-ttl-secs=10"]
        }
      }
    }

    containers {
      image = var.service_images[each.key]
      args  = each.value.args

      dynamic "volume_mounts" {
        for_each = contains(keys(local.service_database), each.key) ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }

      dynamic "volume_mounts" {
        for_each = each.key == "iyi-docs" && local.docs_config.pipeline == "on" ? [1] : []
        content {
          name       = "docs-store"
          mount_path = "/docs-store"
        }
      }

      dynamic "startup_probe" {
        for_each = each.key == "iyi-docs" && local.docs_config.pipeline == "on" ? [1] : []
        content {
          http_get {
            path = "/health"
            port = 8080
          }
        }
      }

      dynamic "env" {
        for_each = try(local.service_database[each.key].secret_env, {})
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }

      dynamic "env" {
        for_each = each.value.env
        content {
          name  = env.key
          value = env.value
        }
      }

      resources {
        limits = {
          cpu    = "1"
          memory = each.key == "iyi-docs" && local.docs_config.pipeline == "on" ? "1Gi" : "512Mi"
        }
        cpu_idle = true
      }

      # The Docs renderer does not need a base URL from the unreleased Hosting site.
      dynamic "env" {
        for_each = each.key == "iyi-docs" ? [] : [1]
        content {
          name  = "PUBLIC_BASE_URL"
          value = lookup(var.public_base_urls, each.value.site, google_firebase_hosting_site.sites[each.value.site].default_url)
        }
      }

      dynamic "env" {
        for_each = each.key == "iyi-sum" ? [1] : []
        content {
          name  = "SUMDB_KEY_NAME"
          value = var.production_namespace_ready ? var.production_sumdb_key_name : "sum-staging.iyi.dev"
        }
      }

      dynamic "env" {
        for_each = each.key == "iyi-proxy" ? [1] : []
        content {
          name  = "PROXY_BUCKET"
          value = data.google_storage_bucket.objects["proxy"].name
        }
      }

      dynamic "env" {
        for_each = each.key == "iyi-sum" ? [1] : []
        content {
          name  = "SUMDB_BUCKET"
          value = data.google_storage_bucket.objects[var.production_namespace_ready ? "sum-production" : "sum-staging"].name
        }
      }
    }
  }

  depends_on = [google_project_service.iyi["run.googleapis.com"]]
}
