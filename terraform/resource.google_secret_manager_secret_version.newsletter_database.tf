# The database URL the newsletter reads at boot. Cloud Run mounts the instance
# socket at /cloudsql/<connection name>; the driver takes that directory from the
# host parameter. The path ends in no socket file name, so iyi-pg uses it as the
# directory.
resource "google_secret_manager_secret_version" "newsletter_database" {
  secret = data.google_secret_manager_secret.newsletter_database.id
  secret_data = join("", [
    "postgres://",
    google_sql_user.newsletter.name,
    ":",
    random_password.newsletter.result,
    "@/",
    google_sql_database.newsletter.name,
    "?host=/cloudsql/",
    google_sql_database_instance.newsletter.connection_name,
  ])
  depends_on = [google_sql_database.newsletter, google_sql_user.newsletter]
}

# Bootstrap creates the container and its grants. Terraform only adds versions.
data "google_secret_manager_secret" "newsletter_database" {
  project   = var.project_id
  secret_id = "iyi-newsletter-database-url"
}
