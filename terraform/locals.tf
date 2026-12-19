locals {
  docs_config           = merge({ pipeline = "off", on_demand = false }, jsondecode(file("${path.module}/../deploy/docs.json")))
  docs_public           = local.docs_config.public
  docs_pipeline_enabled = var.docs_pipeline_ready && try(length(trimspace(var.service_images["iyi-docs-builder"])) > 0 && length(trimspace(var.service_images["iyi-docs-worker"])) > 0, false)
  sites                 = toset(concat(["iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs", "iyi-newsletter"], var.try_accounts_ready ? ["iyi-try", "iyi-guides"] : [], var.docs_accounts_ready ? ["iyi-docs"] : []))

  # Only explicitly supplied, nonempty images are deployed.
  service_definitions = {
    iyi-proxy      = { site = "iyi-proxy", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-proxy", args = ["proxy"], env = { SUM_ORIGIN = google_firebase_hosting_site.sites["iyi-sum"].default_url } }
    iyi-sum        = { site = "iyi-sum", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-sum-reader", args = ["sum"], env = {} }
    iyi-packs      = { site = "iyi-packs", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-packs", args = [], env = { PACKS_URL = lookup(var.public_base_urls, "iyi-packs", google_firebase_hosting_site.sites["iyi-packs"].default_url), IYI_WEB_ENV = "production", DOCS_URL = "https://docs.iyi.dev", PACKS_CATALOG_MAX_AGE = "46800" } }
    iyi-newsletter = { site = "iyi-newsletter", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 1, account = "iyi-newsletter", args = [], env = { BASE_URL = lookup(var.public_base_urls, "iyi-newsletter", google_firebase_hosting_site.sites["iyi-newsletter"].default_url), IYI_WEB_ENV = "production" } }
    iyi-docs       = { site = "iyi-docs", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-docs", args = [], env = { IYI_WEB_ENV = "production", DOCS_DIR = local.docs_config.pipeline == "on" ? "/docs-store" : "/app/docs-store", DOCS_CANONICAL_ORIGIN = "https://docs.iyi.dev" } }
    iyi-try = { site = "iyi-try", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 1, account = "iyi-try", args = [], env = {
      RUNNER_URL           = var.try_accounts_ready ? try(google_cloud_run_v2_service.try_runner["iyi-try-runner"].uri, "") : ""
      RUNNER_AUTH          = "metadata"
      GUIDES_URL           = var.try_accounts_ready ? lookup(var.public_base_urls, "iyi-guides", google_firebase_hosting_site.sites["iyi-guides"].default_url) : ""
      IYI_WEB_ENV          = "production"
      DAILY_RUNNER_SECONDS = tostring(var.try_daily_runner_seconds)
      RUNNER_SLOTS         = "1"
      ROBOTS_MODE          = "noindex"
      BLOCKLIST            = ""
    } }
    iyi-guides = { site = "iyi-guides", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 2, account = "iyi-guides", args = [], env = {
      TRY_URL     = var.try_accounts_ready ? lookup(var.public_base_urls, "iyi-try", google_firebase_hosting_site.sites["iyi-try"].default_url) : ""
      IYI_WEB_ENV = "production"
      ROBOTS      = "noindex"
    } }
    iyi-probe-public   = { site = "iyi-probe", ingress = "INGRESS_TRAFFIC_ALL", max_instances = 1, account = "iyi-probe", args = [], env = { IYI_PROBE_EPOCH = "2" } }
    iyi-probe-internal = { site = "iyi-probe", ingress = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER", max_instances = 1, account = "iyi-probe", args = [], env = { IYI_PROBE_EPOCH = "2" } }
  }

  enabled_services = {
    for name, service in local.service_definitions : name => service
    if try(length(trimspace(var.service_images[name])) > 0, false) && (var.try_accounts_ready || !contains(["iyi-try", "iyi-guides"], name)) && (var.docs_accounts_ready || name != "iyi-docs")
  }

  packs_config   = jsondecode(file("${path.module}/../deploy/packs.json"))
  catalog_config = jsondecode(file("${path.module}/../deploy/packs-catalog.json"))

  job_definitions = merge({
    iyi-ingest = { account = "iyi-ingest", args = ["ingest"], env = {}, timeout = null, max_retries = null }
    iyi-sum-sequencer = { account = "iyi-sum-sequencer", args = ["sequence"], env = {
      PROXY_ORIGIN = try(google_cloud_run_v2_service.services["iyi-proxy"].uri, "")
    }, timeout = null, max_retries = null }
    }, local.packs_config.database_provision ? {
    iyi-packs-catalog = {
      account = "iyi-packs-catalog", args = [], timeout = "1800s", max_retries = 1
      env = {
        PACKS_REQUIRE_TOKEN    = "1"
        PACKS_MIN_MODULES      = tostring(local.catalog_config.min_modules)
        PACKS_REQUIRED_MODULES = join(",", local.catalog_config.required_modules)
        PACKS_REQUIRED_READMES = join(",", local.catalog_config.required_readmes)
      }
    }
  } : {})

  enabled_jobs = {
    for name, account in local.job_definitions : name => account
    if try(length(trimspace(var.service_images[name])) > 0, false)
  }

  newsletter_database_ready     = jsondecode(file("${path.module}/../deploy/newsletter.json")).database_ready
  newsletter_database_provision = jsondecode(file("${path.module}/../deploy/newsletter.json")).database_provision
  service_database = merge(local.newsletter_database_ready ? {
    iyi-newsletter = {
      connection_name = "${var.project_id}:${var.region}:iyi-newsletter"
      secret_env = merge(
        { DATABASE_URL = "iyi-newsletter-database-url" },
        var.enable_newsletter_resend ? { RESEND_API_KEY = "iyi-newsletter-resend-api-key" } : {},
      )
    }
    } : {}, local.packs_config.database_ready ? {
    iyi-packs = {
      connection_name = "${var.project_id}:${var.region}:iyi-newsletter"
      secret_env      = { DATABASE_URL = "iyi-packs-reader-database-url" }
    }
    } : {}, local.docs_config.on_demand ? {
    iyi-docs = {
      connection_name = "${var.project_id}:${var.region}:iyi-newsletter"
      secret_env      = { DATABASE_URL = "iyi-docs-database-url" }
    }
  } : {})

  job_database = local.packs_config.database_provision ? {
    iyi-packs-catalog = {
      connection_name = "${var.project_id}:${var.region}:iyi-newsletter"
      secret_env = {
        DATABASE_URL = "iyi-packs-writer-database-url"
        GITHUB_TOKEN = "iyi-packs-github-token"
      }
    }
  } : {}

  # Try and Guides Hosting sites exist only when their accounts are ready.
  # The committed selection adds individual sites; the legacy flag adds all.
  custom_domains = {
    iyi-docs       = "docs.iyi.dev"
    iyi-packs      = "packs.iyi.dev"
    iyi-proxy      = "proxy.iyi.dev"
    iyi-sum        = "sum.iyi.dev"
    iyi-guides     = "guides.iyi.dev"
    iyi-try        = "try.iyi.dev"
    iyi-newsletter = "newsletter.iyi.dev"
  }
  available_custom_domains = {
    for site, domain in local.custom_domains : site => domain
    if(var.try_accounts_ready || !contains(["iyi-guides", "iyi-try"], site)) && (var.docs_accounts_ready || site != "iyi-docs")
  }
  selected_custom_domains = merge(
    {
      for site in jsondecode(file("${path.module}/../deploy/custom-domains.json")).sites :
      site => local.custom_domains[site]
      if(var.try_accounts_ready || !contains(["iyi-guides", "iyi-try"], site)) && (var.docs_accounts_ready || site != "iyi-docs")
    },
    var.custom_domains_enabled ? local.available_custom_domains : {},
  )
}
