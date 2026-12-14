resource "google_sql_database" "packs" {
  count           = local.packs_config.database_provision ? 1 : 0
  project         = var.project_id
  name            = "packs"
  instance        = google_sql_database_instance.newsletter[0].name
  deletion_policy = "PREVENT"

  lifecycle {
    precondition {
      condition     = local.newsletter_database_provision
      error_message = "Packs requires the newsletter Cloud SQL instance."
    }
  }
}
