# Google Cloud resources for the WhatsApp agents.
#
# The same image runs as two separate Cloud Run services, one per assistant,
# each with its own runtime identity, database, secrets and files:
#
#   piolet   PIOLET's order assistant. Calls the LLM. No access to medical data.
#   doctor   The doctor's prescription sender. Handles health data (lab results,
#            prescriptions). No LLM key, no access to PIOLET's data.
#
# Keeping them apart limits what a compromise or a bug in one can reach, and
# lets the doctor's part meet health-data rules on its own. For production in
# France, health data must be hosted by an HDS-certified provider (Google
# Cloud is certified for the services used here) under a contract that covers
# it: put the doctor's service in its own project, created under that
# contract, by applying this file twice with different `assistants`.
#
#   terraform init
#   terraform plan -var project_id=... -var image=... -var github_repository=owner/repo \
#     -var llm_base_url=... -var llm_model=... -var piolet_phone_number_id=...
#
# Request path (per service):
#   WhatsApp Cloud API --webhook--> Cloud Run (public URL; every POST is
#   HMAC-checked by the app, the subscription GET needs the verify token)
#     -> Cloud SQL Postgres   its own database and user (Cloud SQL connector, IAM-authorised)
#     -> Secret Manager       its own secrets only
#     -> Cloud Storage        doctor only: prescriptions (read-only), lab results (write)
#     -> LLM endpoint         piolet only: any OpenAI-compatible API (var.llm_base_url)
#
# Not created here, described instead:
#   - LLM. Either (a) a hosted OpenAI-compatible endpoint (only llm_base_url /
#     llm_model and the llm-api-key secret change), or (b) a Cloud Run service
#     running Ollama on an NVIDIA L4 GPU (`gpu_zonal_redundancy_disabled`,
#     `nvidia.com/gpu = 1`), private, with roles/run.invoker granted to the
#     piolet runtime account only. Depends on: an Ollama image in Artifact Registry.
#   - Monitoring. Log-based alerts on `inbox.process_failed`,
#     `outbox.send_failed` and `doctor.delivery_unknown` (JSON logs on stdout,
#     parsed by Cloud Logging), and an uptime check on GET /health of each
#     service. Depends on: the service URLs.
#   - Remote state. A GCS backend bucket with versioning, created once by hand.
#   - Database users and passwords: created out of band (`gcloud sql users
#     create`), one per assistant, each owning only its database; the full
#     URL goes into that assistant's DATABASE_URL secret, never into state.

terraform {
  required_version = ">= 1.6"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
  # backend "gcs" { bucket = "<project>-tfstate", prefix = "whatsapp-agents" }
}

# --- Inputs -------------------------------------------------------------------------

variable "project_id" {
  description = "Google Cloud project ID."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, Cloud SQL, the buckets and the image repository."
  type        = string
  default     = "europe-west1"
}

variable "image" {
  description = "Image for the first deploy, e.g. europe-west1-docker.pkg.dev/<project>/apps/whatsapp-agents:<git-sha>. Later deploys are made by CI (see lifecycle blocks)."
  type        = string
}

variable "service_name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "whatsapp-agents"
}

variable "assistants" {
  description = "Which assistants to deploy in this project: piolet, doctor or both."
  type        = set(string)
  default     = ["piolet", "doctor"]
  validation {
    condition     = alltrue([for a in var.assistants : contains(["piolet", "doctor"], a)])
    error_message = "assistants may only contain \"piolet\" and \"doctor\"."
  }
}

variable "piolet_phone_number_id" {
  description = "WhatsApp Cloud API phone number ID PIOLET answers on."
  type        = string
  default     = ""
}

variable "doctor_phone_number_id" {
  description = "WhatsApp Cloud API phone number ID of the doctor."
  type        = string
  default     = ""
}

variable "llm_base_url" {
  description = "OpenAI-compatible LLM endpoint (piolet only)."
  type        = string
  default     = ""
}

variable "llm_model" {
  description = "Model name at that endpoint (piolet only)."
  type        = string
  default     = ""
}

variable "max_instances" {
  description = "Upper bound of instances per service. Per-sender ordering is a Postgres advisory lock, so more than one instance is safe; the limit is database connections (see db_max_connections)."
  type        = number
  default     = 1
}

variable "db_tier" {
  description = "Cloud SQL machine tier."
  type        = string
  default     = "db-f1-micro" # demo size; db-custom-1-3840 or larger for production
}

variable "db_max_connections" {
  description = "max_connections of db_tier (Cloud SQL default: 25 for db-f1-micro, 50 for db-g1-small, 100 for 3.75 GB). Raise it together with db_tier."
  type        = number
  default     = 25
}

variable "db_connections_per_instance" {
  description = "Connection pool of one instance (pool + overflow). A conversation in progress holds up to 2 connections, so an instance runs (n - 2) / 2 conversations at once and queues the rest."
  type        = number
  default     = 10
}

variable "lab_result_retention_days" {
  description = "Received lab results are deleted from the service's bucket after this many days. The practice files what it keeps in its own medical record."
  type        = number
  default     = 90
}

variable "github_repository" {
  description = "owner/name of the GitHub repository whose main branch may deploy (Workload Identity Federation)."
  type        = string
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  all_assistants = {
    piolet = {
      phone_env       = "PIOLET_PHONE_NUMBER_ID"
      phone_number_id = var.piolet_phone_number_id
      memory          = "2Gi" # the speech model for voice notes needs about 1 GiB
      secrets         = ["WHATSAPP_ACCESS_TOKEN", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN", "DATABASE_URL", "LLM_API_KEY"]
      env = {
        LLM_BASE_URL = var.llm_base_url
        LLM_MODEL    = var.llm_model
      }
    }
    doctor = {
      phone_env       = "DOCTOR_PHONE_NUMBER_ID"
      phone_number_id = var.doctor_phone_number_id
      memory          = "1Gi"
      secrets         = ["WHATSAPP_ACCESS_TOKEN", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN", "DATABASE_URL"]
      env = {
        PRESCRIPTIONS_FILE = "/practice/prescriptions.yaml"
        LAB_RESULTS_DIR    = "/lab-results"
      }
    }
  }
  assistants = { for name, cfg in local.all_assistants : name => cfg if contains(var.assistants, name) }
  doctor     = contains(var.assistants, "doctor")

  # One secret per assistant and variable: an assistant can read only its own.
  secrets = merge([
    for name, cfg in local.assistants : {
      for env in cfg.secrets : "${name}/${env}" => {
        assistant = name
        env       = env
        id        = "${var.service_name}-${name}-${lower(replace(env, "_", "-"))}"
      }
    }
  ]...)
}

# --- Container images ------------------------------------------------------------------

resource "google_artifact_registry_repository" "apps" {
  repository_id = "apps"
  location      = var.region
  format        = "DOCKER"
  description   = "Images pushed by CI, tagged with the git commit."

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 20
    }
  }
}

# --- Runtime identities: one per assistant ------------------------------------------------

resource "google_service_account" "runtime" {
  for_each     = local.assistants
  account_id   = "${var.service_name}-${each.key}"
  display_name = "Runtime identity of the ${each.key} assistant"
}

# --- Secrets: each runtime account may read its own and nothing else -------------------
# Values are added out of band (gcloud secrets versions add ...), never
# through Terraform, so they are not stored in state.

resource "google_secret_manager_secret" "app" {
  for_each  = local.secrets
  secret_id = each.value.id
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "runtime_reads_own_secrets" {
  for_each  = local.secrets
  secret_id = google_secret_manager_secret.app[each.key].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime[each.value.assistant].email}"
}

# --- Database: one instance, one database per assistant ---------------------------------

resource "google_sql_database_instance" "main" {
  name                = "${var.service_name}-pg"
  database_version    = "POSTGRES_17"
  region              = var.region
  deletion_protection = true

  settings {
    tier              = var.db_tier
    availability_type = "ZONAL" # REGIONAL for production
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
    }
    ip_configuration {
      # Cloud SQL needs a public or a private address. A public one with no
      # authorised networks accepts connections only through the Cloud SQL
      # connector, which checks the caller's IAM identity (roles/cloudsql.client)
      # and encrypts the traffic; nothing else can connect. For a private
      # address instead: a VPC with private services access, `private_network`
      # here, `ipv4_enabled = false` and Direct VPC egress on the services.
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }
  }
}

resource "google_sql_database" "app" {
  for_each = local.assistants
  name     = "${replace(var.service_name, "-", "_")}_${each.key}"
  instance = google_sql_database_instance.main.name
}

# DATABASE_URL of each assistant (in its secret):
#   postgresql+psycopg://USER:PASSWORD@/<database>?host=/cloudsql/<connection_name>

resource "google_project_iam_member" "runtime_cloudsql_client" {
  for_each = local.assistants
  project  = var.project_id
  role     = "roles/cloudsql.client"
  member   = "serviceAccount:${google_service_account.runtime[each.key].email}"
}

# --- The doctor's files (exercise 2) ------------------------------------------------------

# Prescriptions and the registry. The practice edits prescriptions.yaml and
# uploads PDFs here (console or gcloud storage); the service sees them under
# /practice without a redeploy. The service can only READ this bucket: a bug
# or a compromise of the internet-facing service cannot change which patient
# gets which prescription, or what was approved.
resource "google_storage_bucket" "practice" {
  count                       = local.doctor ? 1 : 0
  name                        = "${var.project_id}-${var.service_name}-practice"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning {
    enabled = true # a bad edit to prescriptions.yaml can be rolled back
  }
}

resource "google_storage_bucket_iam_member" "doctor_reads_practice" {
  count  = local.doctor ? 1 : 0
  bucket = google_storage_bucket.practice[0].name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.runtime["doctor"].email}"
}

# Lab results received from patients. Written by the service, kept only for
# the retention period: no versioning, so a deleted result is really gone.
resource "google_storage_bucket" "lab_results" {
  count                       = local.doctor ? 1 : 0
  name                        = "${var.project_id}-${var.service_name}-lab-results"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  lifecycle_rule {
    condition {
      age = var.lab_result_retention_days
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "doctor_writes_lab_results" {
  count  = local.doctor ? 1 : 0
  bucket = google_storage_bucket.lab_results[0].name
  role   = "roles/storage.objectUser" # write a result, read it back to check it
  member = "serviceAccount:${google_service_account.runtime["doctor"].email}"
}

# --- The application services ---------------------------------------------------------------

resource "google_cloud_run_v2_service" "app" {
  for_each            = local.assistants
  name                = "${var.service_name}-${each.key}"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL" # Meta must reach the webhook
  deletion_protection = false

  template {
    # The link between the service and its identity: every Google API call the
    # app makes (its secrets, Cloud SQL, the buckets) is made as this account.
    service_account = google_service_account.runtime[each.key].email

    scaling {
      min_instance_count = 1 # no cold start on a customer's first message
      max_instance_count = var.max_instances
    }

    containers {
      image = var.image

      resources {
        limits = {
          cpu    = "2"
          memory = each.value.memory
        }
        # Replies are produced after the webhook has been answered 200, in a
        # background task, and the recovery sweep runs between requests: CPU
        # must stay allocated.
        cpu_idle          = false
        startup_cpu_boost = true
      }

      env {
        name  = "APP_ENV"
        value = "production"
      }
      env {
        name  = "WHATSAPP_TRANSPORT"
        value = "meta"
      }
      env {
        name  = each.value.phone_env
        value = each.value.phone_number_id
      }
      env {
        name  = "DB_POOL_SIZE"
        value = tostring(ceil(var.db_connections_per_instance / 2))
      }
      env {
        name  = "DB_MAX_OVERFLOW"
        value = tostring(floor(var.db_connections_per_instance / 2))
      }
      dynamic "env" {
        for_each = each.value.env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = toset(each.value.secrets)
        content {
          name = env.value
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app["${each.key}/${env.value}"].secret_id
              version = "latest"
            }
          }
        }
      }

      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      dynamic "volume_mounts" {
        for_each = each.key == "doctor" ? { practice = "/practice", lab-results = "/lab-results" } : {}
        content {
          name       = volume_mounts.key
          mount_path = volume_mounts.value
        }
      }

      startup_probe {
        http_get {
          path = "/health"
        }
        period_seconds    = 3
        failure_threshold = 10
      }
      liveness_probe {
        http_get {
          path = "/health"
        }
        period_seconds = 30
      }
    }

    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.main.connection_name]
      }
    }
    dynamic "volumes" {
      for_each = each.key == "doctor" ? {
        practice    = { bucket = google_storage_bucket.practice[0].name, read_only = true }
        lab-results = { bucket = google_storage_bucket.lab_results[0].name, read_only = false }
      } : {}
      content {
        name = volumes.key
        gcs {
          bucket    = volumes.value.bucket
          read_only = volumes.value.read_only
        }
      }
    }
  }

  # CI deploys each new image (gcloud run deploy --no-traffic, smoke test,
  # then move traffic). Terraform owns everything else; without this, the next
  # `terraform apply` would roll the service back to var.image.
  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
      traffic,
      client,
      client_version,
    ]
    # Every instance of every service may open its whole pool at once; that
    # must fit in the database, with 5 connections kept for migration jobs
    # and Cloud SQL's own. Past it, requests would wait on the database and
    # fail. Raise db_tier and db_max_connections to allow more instances.
    precondition {
      condition     = length(local.assistants) * var.max_instances * var.db_connections_per_instance <= var.db_max_connections - 5
      error_message = "Too many database connections: ${length(local.assistants)} services x ${var.max_instances} instances x ${var.db_connections_per_instance} connections exceeds db_max_connections (${var.db_max_connections}) - 5. Lower max_instances or raise db_tier and db_max_connections."
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.runtime_reads_own_secrets,
    google_project_iam_member.runtime_cloudsql_client,
    google_storage_bucket_iam_member.doctor_reads_practice,
    google_storage_bucket_iam_member.doctor_writes_lab_results,
  ]
}

# Meta calls the webhook without Google credentials, so the services are
# public. Authenticity is checked by the app: the X-Hub-Signature-256 HMAC on
# every POST and the verify token on the subscription GET.
resource "google_cloud_run_v2_service_iam_member" "public_webhook" {
  for_each = local.assistants
  name     = google_cloud_run_v2_service.app[each.key].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# --- Database migrations: one job per assistant database ---------------------------------
# Same image and identity; run by CI before each deploy:
#   gcloud run jobs execute whatsapp-agents-<assistant>-migrate --region <region> --wait

resource "google_cloud_run_v2_job" "migrate" {
  for_each            = local.assistants
  name                = "${var.service_name}-${each.key}-migrate"
  location            = var.region
  deletion_protection = false

  template {
    template {
      service_account = google_service_account.runtime[each.key].email
      max_retries     = 0

      containers {
        image   = var.image
        command = ["alembic", "upgrade", "head"]

        env {
          name = "DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app["${each.key}/DATABASE_URL"].secret_id
              version = "latest"
            }
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.main.connection_name]
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.runtime_reads_own_secrets,
    google_project_iam_member.runtime_cloudsql_client,
  ]
}

# --- Deploy identity for CI: Workload Identity Federation, no stored key ----------------

resource "google_service_account" "deploy" {
  account_id   = "${var.service_name}-deploy"
  display_name = "GitHub Actions deploys of ${var.github_repository}"
}

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  display_name              = "GitHub Actions"
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-oidc"
  display_name                       = "GitHub OIDC"
  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
    "attribute.ref"        = "assertion.ref"
  }
  # Only this repository's main branch can get a token at all.
  attribute_condition = "assertion.repository == '${var.github_repository}' && assertion.ref == 'refs/heads/main'"
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "github_impersonates_deploy" {
  service_account_id = google_service_account.deploy.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository/${var.github_repository}"
}

# What a deploy needs: push images, update services and jobs, run jobs, and
# start revisions as the runtime accounts (actAs). Nothing else.
resource "google_artifact_registry_repository_iam_member" "deploy_pushes_images" {
  repository = google_artifact_registry_repository.apps.name
  location   = var.region
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.deploy.email}"
}

resource "google_project_iam_member" "deploy_runs_services" {
  project = var.project_id
  role    = "roles/run.developer"
  member  = "serviceAccount:${google_service_account.deploy.email}"
}

resource "google_service_account_iam_member" "deploy_acts_as_runtime" {
  for_each           = local.assistants
  service_account_id = google_service_account.runtime[each.key].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deploy.email}"
}

# --- Outputs ----------------------------------------------------------------------------

output "webhook_urls" {
  description = "Set each as the callback URL of the matching number in the Meta app."
  value       = { for name, service in google_cloud_run_v2_service.app : name => "${service.uri}/webhook" }
}

output "runtime_service_accounts" {
  value = { for name, account in google_service_account.runtime : name => account.email }
}

output "practice_bucket" {
  description = "Where the doctor uploads prescriptions.yaml and the prescription PDFs."
  value       = local.doctor ? google_storage_bucket.practice[0].name : null
}

output "github_repository_variables" {
  description = "Repository variables for .github/workflows/ci.yml."
  value = {
    GCP_PROJECT_ID             = var.project_id
    GCP_REGION                 = var.region
    GCP_WIF_PROVIDER           = google_iam_workload_identity_pool_provider.github.name
    GCP_DEPLOY_SERVICE_ACCOUNT = google_service_account.deploy.email
    DEPLOY_ASSISTANTS          = join(" ", sort(tolist(var.assistants)))
  }
}
