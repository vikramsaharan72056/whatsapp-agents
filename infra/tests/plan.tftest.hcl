# Applies the configuration to a mocked Google provider: no project and no
# credentials needed, so CI runs it on every change. It checks the wiring
# that `terraform validate` cannot: which resources exist for which
# assistants, and who may read what.
#
#   terraform init -backend=false && terraform test

mock_provider "google" {}

# Realistic, distinct identities, so "runs as its own account" is a real check.
override_resource {
  target = google_service_account.runtime["piolet"]
  values = {
    email = "whatsapp-agents-piolet@demo-project.iam.gserviceaccount.com"
    name  = "projects/demo-project/serviceAccounts/whatsapp-agents-piolet@demo-project.iam.gserviceaccount.com"
  }
}
override_resource {
  target = google_service_account.runtime["doctor"]
  values = {
    email = "whatsapp-agents-doctor@demo-project.iam.gserviceaccount.com"
    name  = "projects/demo-project/serviceAccounts/whatsapp-agents-doctor@demo-project.iam.gserviceaccount.com"
  }
}
override_resource {
  target = google_service_account.deploy
  values = {
    email = "whatsapp-agents-deploy@demo-project.iam.gserviceaccount.com"
    name  = "projects/demo-project/serviceAccounts/whatsapp-agents-deploy@demo-project.iam.gserviceaccount.com"
  }
}

variables {
  project_id             = "demo-project"
  image                  = "europe-west1-docker.pkg.dev/demo-project/apps/whatsapp-agents:abc123"
  github_repository      = "owner/whatsapp-agents"
  piolet_phone_number_id = "111"
  doctor_phone_number_id = "222"
  llm_base_url           = "https://llm.example/v1"
  llm_model              = "some-model"
}

run "both_assistants_are_isolated" {
  command = apply # mocked provider: nothing is created

  assert {
    condition     = length(google_cloud_run_v2_service.app) == 2 && length(google_service_account.runtime) == 2
    error_message = "each assistant needs its own service and runtime identity"
  }
  assert {
    condition     = google_cloud_run_v2_service.app["piolet"].template[0].service_account == google_service_account.runtime["piolet"].email
    error_message = "the piolet service must run as the piolet identity"
  }
  assert {
    condition     = google_service_account.runtime["piolet"].email != google_service_account.runtime["doctor"].email
    error_message = "the two assistants must not share an identity"
  }
  assert {
    condition     = google_secret_manager_secret_iam_member.runtime_reads_own_secrets["doctor/DATABASE_URL"].member == "serviceAccount:${google_service_account.runtime["doctor"].email}"
    error_message = "a secret must be readable by its own assistant only"
  }
  assert {
    condition     = !contains(keys(google_secret_manager_secret.app), "doctor/LLM_API_KEY")
    error_message = "the doctor's service must not get the LLM key"
  }
  assert {
    condition     = google_storage_bucket_iam_member.doctor_reads_practice[0].role == "roles/storage.objectViewer"
    error_message = "the service must not be able to change prescriptions or approvals"
  }
  assert {
    condition     = one([for c in google_storage_bucket.lab_results[0].lifecycle_rule[0].condition : c.age]) == 90
    error_message = "lab results must have a retention period"
  }
  assert {
    condition     = google_sql_database_instance.main.settings[0].ip_configuration[0].ipv4_enabled
    error_message = "Cloud SQL needs a public (connector-only) or a private address"
  }
}

run "piolet_only_has_no_medical_resources" {
  command = apply # mocked provider: nothing is created

  variables {
    assistants = ["piolet"]
  }

  assert {
    condition     = keys(google_cloud_run_v2_service.app) == ["piolet"]
    error_message = "only the piolet service should be planned"
  }
  assert {
    condition     = length(google_storage_bucket.practice) == 0 && length(google_storage_bucket.lab_results) == 0
    error_message = "no doctor buckets without the doctor assistant"
  }
}

run "connection_budget_is_enforced" {
  command = plan

  # 2 services x 3 instances x 10 connections = 60 > 25 - 5 on db-f1-micro.
  variables {
    max_instances = 3
  }
  expect_failures = [google_cloud_run_v2_service.app]
}

run "a_bigger_database_allows_more_instances" {
  command = apply # mocked provider: nothing is created

  variables {
    max_instances      = 3
    db_tier            = "db-custom-1-3840"
    db_max_connections = 100
  }
  assert {
    condition     = google_sql_database_instance.main.settings[0].tier == "db-custom-1-3840"
    error_message = "the tier must follow db_tier"
  }
}
