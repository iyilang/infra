locals {
  sites = toset(["iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs", "iyi-newsletter"])

  # Only explicitly supplied, nonempty images are deployed.
  service_definitions = {
    iyi-proxy          = { site = "iyi-proxy", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-proxy", args = ["proxy"], env = { SUM_ORIGIN = google_firebase_hosting_site.sites["iyi-sum"].default_url } }
    iyi-sum            = { site = "iyi-sum", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-sum-reader", args = ["sum"], env = {} }
    iyi-packs          = { site = "iyi-packs", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-packs", args = [], env = { PACKS_URL = lookup(var.public_base_urls, "iyi-packs", google_firebase_hosting_site.sites["iyi-packs"].default_url), IYI_WEB_ENV = "production" } }
    iyi-newsletter     = { site = "iyi-newsletter", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 1, account = "iyi-newsletter", args = [], env = { BASE_URL = lookup(var.public_base_urls, "iyi-newsletter", google_firebase_hosting_site.sites["iyi-newsletter"].default_url), IYI_WEB_ENV = "production" } }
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

  newsletter_database_ready     = jsondecode(file("${path.module}/../deploy/newsletter.json")).database_ready
  newsletter_database_provision = jsondecode(file("${path.module}/../deploy/newsletter.json")).database_provision
  service_database = local.newsletter_database_ready ? {
    iyi-newsletter = {
      connection_name = "${var.project_id}:${var.region}:iyi-newsletter"
      secret_env = merge(
        { DATABASE_URL = "iyi-newsletter-database-url" },
        var.enable_newsletter_resend ? { RESEND_API_KEY = "iyi-newsletter-resend-api-key" } : {},
      )
    }
  } : {}

  custom_domains = {
    iyi-proxy = "proxy.iyi.dev"
    iyi-sum   = "sum.iyi.dev"
  }
}
