data "google_service_account" "runtime" {
  for_each = toset(concat([
    "iyi-proxy",
    "iyi-sum-reader",
    "iyi-sum-sequencer",
    "iyi-ingest",
    "iyi-probe",
    "iyi-packs",
    "iyi-newsletter",
  ], var.try_accounts_ready ? ["iyi-try", "iyi-try-runner", "iyi-guides"] : [], var.docs_accounts_ready ? ["iyi-docs"] : [], local.packs_config.database_provision ? ["iyi-packs-catalog"] : []))

  project    = var.project_id
  account_id = each.value
}
