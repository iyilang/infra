resource "google_firebase_hosting_site" "sites" {
  provider        = google-beta
  for_each        = local.sites
  project         = var.project_id
  site_id         = each.value
  deletion_policy = "PREVENT"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_firebase_hosting_custom_domain" "sites" {
  provider              = google-beta
  for_each              = local.selected_custom_domains
  project               = var.project_id
  site_id               = google_firebase_hosting_site.sites[each.key].site_id
  custom_domain         = each.value
  wait_dns_verification = false
  deletion_policy       = "PREVENT"

  lifecycle {
    precondition {
      condition = (
        try(toset(keys(jsondecode(file("${path.module}/../deploy/custom-domains.json")))) == toset(["sites"]), false) &&
        can(tolist(jsondecode(file("${path.module}/../deploy/custom-domains.json")).sites)) &&
        length(tolist(jsondecode(file("${path.module}/../deploy/custom-domains.json")).sites)) ==
        length(toset(jsondecode(file("${path.module}/../deploy/custom-domains.json")).sites))
      )
      error_message = "Custom-domain selection must contain only a unique sites list."
    }
  }
}
