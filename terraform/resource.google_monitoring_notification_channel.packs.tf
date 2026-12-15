resource "google_monitoring_notification_channel" "packs" {
  project      = var.project_id
  display_name = "Packs catalog alerts"
  type         = "email"
  labels = {
    email_address = "jason@waldrip.net"
  }
  enabled = true
}
