resource "google_cloud_run_v2_service" "try_proof" {
  for_each = var.try_accounts_ready && try(
    length(trimspace(var.service_images["iyi-try"])) > 0 && length(trimspace(var.service_images["iyi-try-runner"])) > 0,
    false,
  ) ? { "iyi-try-proof" = var.service_images["iyi-try"] } : {}

  project              = var.project_id
  name                 = each.key
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = false
  deletion_protection  = false

  scaling {
    min_instance_count = 0
    max_instance_count = 1
  }

  template {
    service_account = data.google_service_account.runtime["iyi-try"].email
    timeout         = "60s"

    scaling {
      max_instance_count = 1
    }

    containers {
      image = each.value
      args  = local.service_definitions["iyi-try"].args

      dynamic "env" {
        for_each = merge(local.service_definitions["iyi-try"].env, { RUNNER_URL = "" })
        content {
          name  = env.key
          value = env.value
        }
      }

      env {
        name  = "PUBLIC_BASE_URL"
        value = lookup(var.public_base_urls, "iyi-try", google_firebase_hosting_site.sites["iyi-try"].default_url)
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle = true
      }
    }
  }

  # The rollout driver owns proof revisions and routing after initial creation.
  lifecycle {
    ignore_changes = [template, traffic, client, client_version, custom_audiences]
  }

  depends_on = [google_project_service.iyi["run.googleapis.com"]]
}
