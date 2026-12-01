# The newsletter's own Cloud SQL instance, dedicated to it. It is not the shared
# crystal-postgres instance in crystalshards-org.
#
# Public IPv4 has no authorized networks. Connector access is controlled by IAM.
# The dedicated instance permits the newsletter user its default cloudsqlsuperuser role.
resource "google_sql_database_instance" "newsletter" {
  count               = local.newsletter_database_provision ? 1 : 0
  project             = var.project_id
  name                = "iyi-newsletter"
  region              = var.region
  database_version    = "POSTGRES_16"
  deletion_protection = true

  settings {
    tier                        = "db-f1-micro"
    edition                     = "ENTERPRISE"
    availability_type           = "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = true
    disk_autoresize_limit       = 10
    deletion_protection_enabled = true

    ip_configuration {
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = false
      backup_retention_settings {
        retained_backups = 7
        retention_unit   = "COUNT"
      }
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
  count           = local.newsletter_database_provision ? 1 : 0
  project         = var.project_id
  name            = "newsletter"
  instance        = google_sql_database_instance.newsletter[0].name
  deletion_policy = "PREVENT"
}

