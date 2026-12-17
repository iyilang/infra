mock_provider "google" {}
mock_provider "google-beta" {}

variables {
  docs_accounts_ready = true
  docs_pipeline_ready = true
}

run "defaults" {
  command = plan
  variables {
    public_base_urls = {}
  }
}

run "other_site_only" {
  command = plan
  variables {
    public_base_urls = { iyi-proxy = "https://proxy.example" }
  }
}

run "explicit_hosting_pair" {
  command = plan
  variables {
    public_base_urls = {
      iyi-guides = "https://iyi-guides.web.app"
      iyi-try    = "https://iyi-try.web.app"
    }
  }
}

run "permanent_pair" {
  command = plan
  variables {
    public_base_urls = {
      iyi-guides = "https://guides.iyi.dev"
      iyi-try    = "https://try.iyi.dev"
    }
  }
}

run "one_origin" {
  command = plan
  variables {
    public_base_urls = { iyi-guides = "https://guides.iyi.dev" }
  }
  expect_failures = [var.public_base_urls]
}

run "trailing_slash" {
  command = plan
  variables {
    public_base_urls = {
      iyi-guides = "https://guides.iyi.dev/"
      iyi-try    = "https://try.iyi.dev"
    }
  }
  expect_failures = [var.public_base_urls]
}

run "swapped_origins" {
  command = plan
  variables {
    public_base_urls = {
      iyi-guides = "https://try.iyi.dev"
      iyi-try    = "https://guides.iyi.dev"
    }
  }
  expect_failures = [var.public_base_urls]
}

run "mixed_origins" {
  command = plan
  variables {
    public_base_urls = {
      iyi-guides = "https://iyi-guides.web.app"
      iyi-try    = "https://try.iyi.dev"
    }
  }
  expect_failures = [var.public_base_urls]
}

run "null_origin" {
  command = plan
  variables {
    public_base_urls = {
      iyi-guides = null
      iyi-try    = "https://try.iyi.dev"
    }
  }
  expect_failures = [var.public_base_urls]
}
