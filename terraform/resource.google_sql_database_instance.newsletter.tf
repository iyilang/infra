# The newsletter's own Cloud SQL instance, dedicated to it. It is not the shared
# crystal-postgres instance in crystalshards-org.
#
# Public IPv4 is on, with no authorized networks and ssl_mode ENCRYPTED_ONLY, so
# plain TCP is refused. The only client path is the Cloud SQL connector from a
# Cloud Run service whose runtime account holds roles/cloudsql.client on this
# instance (granted by bootstrap, with an IAM condition on the instance name).
#
# The newsletter user keeps the default cloudsqlsuperuser role. That is accepted
# because nothing else connects to this instance. It is the reason this differs
# from the shared-instance plan.
resource "google_sql_database_instance" "newsletter" {
  project             = var.project_id
  name                = "iyi-newsletter"
  region              = var.region
  database_version    = "POSTGRES_16"
  deletion_protection = true

  settings {
    tier                  = "db-f1-micro"
    edition               = "ENTERPRISE"
    availability_type     = "ZONAL"
    disk_type             = "PD_SSD"
    disk_size             = 10
    disk_autoresize       = true
    disk_autoresize_limit = 10

    ip_configuration {
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled = true
    }

    maintenance_window {
      day  = 7
      hour = 8
    }

    database_flags {
      name  = "max_connections"
      value = "25"
    }
  }

  depends_on = [google_project_service.iyi["sqladmin.googleapis.com"]]
}

resource "google_sql_database" "newsletter" {
  project  = var.project_id
  name     = "newsletter"
  instance = google_sql_database_instance.newsletter.name
}

resource "google_sql_user" "newsletter" {
  project  = var.project_id
  name     = "newsletter"
  instance = google_sql_database_instance.newsletter.name
  password = random_password.newsletter.result
}

# Alphanumeric only, so the password needs no escaping inside the URL.
resource "random_password" "newsletter" {
  length  = 40
  special = false
}
