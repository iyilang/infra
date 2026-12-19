mock_provider "google" {}
mock_provider "google-beta" {}

variables {
  try_accounts_ready  = true
  docs_accounts_ready = true
  docs_pipeline_ready = true
  service_images = {
    iyi-try-runner = "example.invalid/try-runner:test"
  }
}

run "selected_domains_only" {
  command = plan

  variables {
    custom_domains_enabled = false
  }

  assert {
    condition     = join(",", keys(google_firebase_hosting_custom_domain.sites)) == "iyi-docs,iyi-guides,iyi-newsletter,iyi-packs,iyi-try"
    error_message = "The committed selection must create the Docs, Guides, Newsletter, Packs and Try domains."
  }

  assert {
    condition = (
      google_firebase_hosting_custom_domain.sites["iyi-docs"].custom_domain == "docs.iyi.dev" &&
      google_firebase_hosting_custom_domain.sites["iyi-guides"].custom_domain == "guides.iyi.dev" &&
      google_firebase_hosting_custom_domain.sites["iyi-newsletter"].custom_domain == "newsletter.iyi.dev" &&
      google_firebase_hosting_custom_domain.sites["iyi-packs"].custom_domain == "packs.iyi.dev" &&
      google_firebase_hosting_custom_domain.sites["iyi-try"].custom_domain == "try.iyi.dev"
    )
    error_message = "Each site must keep its own custom domain."
  }

  assert {
    condition = alltrue([
      for domain in google_firebase_hosting_custom_domain.sites :
      domain.deletion_policy == "PREVENT" && domain.wait_dns_verification == false
    ])
    error_message = "Selected domains must preserve deletion protection and defer DNS verification."
  }
}

run "legacy_flag_adds_all" {
  command = plan

  variables {
    custom_domains_enabled = true
  }

  assert {
    condition     = join(",", keys(google_firebase_hosting_custom_domain.sites)) == "iyi-docs,iyi-guides,iyi-newsletter,iyi-packs,iyi-proxy,iyi-sum,iyi-try"
    error_message = "The legacy flag must retain its all-domain behavior."
  }
}

run "accounts_not_ready_selected_only" {
  command = plan

  variables {
    try_accounts_ready     = false
    custom_domains_enabled = false
  }

  assert {
    condition     = join(",", keys(google_firebase_hosting_custom_domain.sites)) == "iyi-docs,iyi-newsletter,iyi-packs"
    error_message = "Disabled Try accounts must defer their domains without affecting Docs or Packs."
  }
}

run "accounts_not_ready_legacy_flag" {
  command = plan

  variables {
    try_accounts_ready     = false
    custom_domains_enabled = true
  }

  assert {
    condition     = join(",", keys(google_firebase_hosting_custom_domain.sites)) == "iyi-docs,iyi-newsletter,iyi-packs,iyi-proxy,iyi-sum"
    error_message = "The legacy flag must add only sites available without Try accounts."
  }
}

run "docs_account_not_ready" {
  command = plan

  variables {
    docs_accounts_ready = jsondecode(file("../deploy/docs.json")).public
  }

  assert {
    condition     = contains(keys(google_firebase_hosting_custom_domain.sites), "iyi-docs") == var.docs_accounts_ready
    error_message = "The selected Docs domain must exist exactly when its account is ready."
  }
}

run "docs_account_not_ready_legacy_flag" {
  command = plan

  variables {
    docs_accounts_ready    = jsondecode(file("../deploy/docs.json")).public
    custom_domains_enabled = true
  }

  assert {
    condition     = contains(keys(google_firebase_hosting_custom_domain.sites), "iyi-docs") == var.docs_accounts_ready
    error_message = "The legacy flag must create a Docs domain only when its account is ready."
  }
}
