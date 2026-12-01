locals {
  sites = toset(["iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs"])

  # Only explicitly supplied, nonempty images are deployed.
  service_definitions = {
    iyi-proxy          = { site = "iyi-proxy", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-proxy", args = ["proxy"], env = { SUM_ORIGIN = google_firebase_hosting_site.sites["iyi-sum"].default_url } }
    iyi-sum            = { site = "iyi-sum", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-sum-reader", args = ["sum"], env = {} }
    iyi-packs          = { site = "iyi-packs", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-packs", args = [], env = {} }
    iyi-probe-public   = { site = "iyi-probe", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 1, account = "iyi-probe", args = [], env = {} }
    iyi-probe-internal = { site = "iyi-probe", ingress = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER", max_instances = 1, account = "iyi-probe", args = [], env = {} }
  }

  enabled_services = {
    for name, service in local.service_definitions : name => service
    if try(length(trimspace(var.service_images[name])) > 0, false)
  }

  job_definitions = {
    iyi-ingest = { account = "iyi-ingest", args = ["ingest"], env = {} }
    iyi-sum-sequencer = { account = "iyi-sum-sequencer", args = ["sequence"], env = {
      PROXY_ORIGIN = try(google_cloud_run_v2_service.services["iyi-proxy"].uri, "")
    } }
  }

  enabled_jobs = {
    for name, account in local.job_definitions : name => account
    if try(length(trimspace(var.service_images[name])) > 0, false)
  }

  # Cloud SQL instance and Secret Manager env for a service, keyed by service
  # name. Kept beside service_definitions so no existing entry changes shape.
  # A service with no entry gets neither; iyi-newsletter has one.
  service_database = {
    iyi-newsletter = {
      connection_name = google_sql_database_instance.newsletter.connection_name
      secret_env = merge(
        { DATABASE_URL = data.google_secret_manager_secret.newsletter_database.secret_id },
        var.enable_newsletter_resend ? { RESEND_API_KEY = "iyi-newsletter-resend-api-key" } : {},
      )
    }
  }

  custom_domains = {
    iyi-proxy = "proxy.iyi.dev"
    iyi-sum   = "sum.iyi.dev"
  }
}
