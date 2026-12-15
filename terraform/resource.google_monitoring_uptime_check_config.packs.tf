resource "google_monitoring_uptime_check_config" "packs" {
  project      = var.project_id
  display_name = "Packs catalog health"
  timeout      = "10s"
  period       = "900s"

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = "packs.iyi.dev"
    }
  }
  http_check {
    path           = "/health/catalog"
    port           = 443
    request_method = "GET"
    use_ssl        = true
    validate_ssl   = true
    accepted_response_status_codes {
      status_value = 200
    }
  }
}
