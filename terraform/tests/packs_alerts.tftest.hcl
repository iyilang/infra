mock_provider "google" {}
mock_provider "google-beta" {}

run "packs_alerts" {
  command = plan
  variables {
    docs_accounts_ready = true
    docs_pipeline_ready = true
    service_images      = { iyi-packs-catalog = "example.test/packs-catalog:approved" }
  }
  override_data {
    target = data.google_service_account.runtime["iyi-packs-catalog"]
    values = { email = "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com" }
  }
  assert {
    condition = (
      google_monitoring_notification_channel.packs.labels.email_address == "jason@waldrip.net" &&
      google_monitoring_uptime_check_config.packs.period == "900s" &&
      google_monitoring_alert_policy.packs.combiner == "OR"
    )
    error_message = "Packs monitoring must retain the approved recipient, cadence, and policy."
  }
}
