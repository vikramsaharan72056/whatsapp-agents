# Google Cloud resources for the WhatsApp agents service.
#
# One Cloud Run service runs both assistants (PIOLET on one WhatsApp number,
# the doctor on another). It runs as its own service account, which is given
# exactly the access it needs: its secrets, its database and its bucket.
#
#   terraform init && terraform plan -var project_id=... -var image=...
#
# Request path:
#   WhatsApp Cloud API --webhook--> Cloud Run "whatsapp-agents" (public URL,
#   every request signature-checked by the app)
#     -> Cloud SQL Postgres     inbox, quotes, reservations, deliveries (unix socket)
#     -> Secret Manager         WhatsApp token / app secret / verify token, DB URL, LLM key
#     -> Cloud Storage bucket   mounted at /practice: the doctor's prescriptions.yaml,
#                               prescription PDFs, received lab results
#     -> LLM endpoint           any OpenAI-compatible API (var.llm_base_url), see below
#
# Not created here, described instead:
#   - LLM. Locally the app uses Ollama. In GCP either (a) a hosted OpenAI-
#     compatible endpoint (only llm_base_url / llm_model and the llm-api-key
#     secret change), or (b) a second Cloud Run service running Ollama on an
#     NVIDIA L4 GPU (`gpu_zonal_redundancy_disabled`, `nvidia.com/gpu = 1`),
#     reached privately by this service with roles/run.invoker granted to
#     google_service_account.runtime. Depends on: Artifact Registry image of Ollama.
#   - Monitoring. Log-based alert on `inbox.process_failed` / `outbox.send_failed`
#     events (the app logs JSON to stdout, which Cloud Logging parses), and an
#     uptime check on GET /health. Depends on: the service URL.
#   - Remote state. A GCS backend bucket with versioning, created once by hand.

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
  description = "Region for Cloud Run, Cloud SQL and the bucket."
  type        = string
  default     = "europe-west1"
}

variable "image" {
  description = "Container image to run, e.g. europe-west1-docker.pkg.dev/<project>/apps/whatsapp-agents:<git-sha>."
  type        = string
}

variable "service_name" {
  description = "Cloud Run service name; also prefixes the other resources."
  type        = string
  default     = "whatsapp-agents"
}

variable "piolet_phone_number_id" {
  description = "WhatsApp Cloud API phone number ID PIOLET answers on (empty = disabled)."
  type        = string
  default     = ""
}

variable "doctor_phone_number_id" {
  description = "WhatsApp Cloud API phone number ID of the doctor (empty = disabled)."
  type        = string
  default     = ""
}

variable "llm_base_url" {
  description = "OpenAI-compatible LLM endpoint."
  type        = string
}

variable "llm_model" {
  description = "Model name at that endpoint."
  type        = string
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  # Secret values are added out of band (gcloud secrets versions add ...),
  # never through Terraform, so they are not stored in state.
  secrets = {
    WHATSAPP_ACCESS_TOKEN = "${var.service_name}-whatsapp-access-token"
    WHATSAPP_APP_SECRET   = "${var.service_name}-whatsapp-app-secret"
    WHATSAPP_VERIFY_TOKEN = "${var.service_name}-whatsapp-verify-token"
    DATABASE_URL          = "${var.service_name}-database-url"
    LLM_API_KEY           = "${var.service_name}-llm-api-key"
  }
  practice_mount = "/practice"
}

# --- Runtime identity ----------------------------------------------------------------

resource "google_service_account" "runtime" {
  account_id   = "${var.service_name}-run"
  display_name = "Runtime identity of the ${var.service_name} Cloud Run service"
}

# --- Secrets: the service account may read these and nothing else -------------------

resource "google_secret_manager_secret" "app" {
  for_each  = local.secrets
  secret_id = each.value
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "runtime_reads_secrets" {
  for_each  = google_secret_manager_secret.app
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

# --- Database ------------------------------------------------------------------------

resource "google_sql_database_instance" "main" {
  name                = "${var.service_name}-pg"
  database_version    = "POSTGRES_17"
  region              = var.region
  deletion_protection = true

  settings {
    tier              = "db-f1-micro" # demo size; db-custom-1-3840 or larger for production
    availability_type = "ZONAL"       # REGIONAL for production
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
    }
    ip_configuration {
      # Reached through the Cloud SQL connector (unix socket); no public IP.
      ipv4_enabled = false
      # Private IP needs a VPC with private services access (not shown):
      # private_network = google_compute_network.main.id
    }
  }
}

resource "google_sql_database" "app" {
  name     = "whatsapp_agents"
  instance = google_sql_database_instance.main.name
}

# The database user and its password are created out of band and the full URL
# is stored in the DATABASE_URL secret:
#   postgresql+psycopg://USER:PASSWORD@/whatsapp_agents?host=/cloudsql/<connection_name>

resource "google_project_iam_member" "runtime_cloudsql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# --- The practice's files (exercise 2) ----------------------------------------------
# The doctor edits prescriptions.yaml and uploads PDFs here (console or gsutil);
# the service sees them under /practice without a redeploy.

resource "google_storage_bucket" "practice" {
  name                        = "${var.project_id}-${var.service_name}-practice"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning {
    enabled = true # a bad edit to prescriptions.yaml can be rolled back
  }
}

resource "google_storage_bucket_iam_member" "runtime_uses_practice_bucket" {
  bucket = google_storage_bucket.practice.name
  role   = "roles/storage.objectUser" # read prescriptions, write lab results
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# --- The application service ---------------------------------------------------------

resource "google_cloud_run_v2_service" "app" {
  name                = var.service_name
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL" # Meta must reach the webhook
  deletion_protection = false

  template {
    # The link between the service and its identity: every Google API call the
    # app makes (secrets, Cloud SQL, the bucket) is made as this account.
    service_account = google_service_account.runtime.email

    scaling {
      min_instance_count = 1 # no cold start on a customer's first message
      # One instance: messages from one sender are serialised with an
      # in-process lock. Raising this needs that lock moved to Postgres
      # (pg_advisory_xact_lock on the sender) first.
      max_instance_count = 1
    }

    containers {
      image = var.image

      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi" # the speech model needs about 1 GiB
        }
        # Replies are produced after the webhook has been answered 200, in a
        # background task: CPU must stay allocated between requests.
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
        name  = "PIOLET_PHONE_NUMBER_ID"
        value = var.piolet_phone_number_id
      }
      env {
        name  = "DOCTOR_PHONE_NUMBER_ID"
        value = var.doctor_phone_number_id
      }
      env {
        name  = "LLM_BASE_URL"
        value = var.llm_base_url
      }
      env {
        name  = "LLM_MODEL"
        value = var.llm_model
      }
      env {
        name  = "PRESCRIPTIONS_FILE"
        value = "${local.practice_mount}/prescriptions.yaml"
      }
      env {
        name  = "LAB_RESULTS_DIR"
        value = "${local.practice_mount}/lab_results"
      }

      dynamic "env" {
        for_each = local.secrets
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app[env.key].secret_id
              version = "latest"
            }
          }
        }
      }

      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      volume_mounts {
        name       = "practice"
        mount_path = local.practice_mount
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
    volumes {
      name = "practice"
      gcs {
        bucket    = google_storage_bucket.practice.name
        read_only = false
      }
    }
  }

  # The identity must be able to read its secrets before the first revision starts.
  depends_on = [
    google_secret_manager_secret_iam_member.runtime_reads_secrets,
    google_project_iam_member.runtime_cloudsql_client,
    google_storage_bucket_iam_member.runtime_uses_practice_bucket,
  ]
}

# Meta calls the webhook without Google credentials, so the service is public.
# Authenticity is checked by the app: the X-Hub-Signature-256 HMAC on every
# POST and the verify token on the subscription GET.
resource "google_cloud_run_v2_service_iam_member" "public_webhook" {
  name     = google_cloud_run_v2_service.app.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# --- Database migrations ---------------------------------------------------------------
# Same image and identity; run once per deploy, before traffic moves:
#   gcloud run jobs execute whatsapp-agents-migrate --region <region> --wait

resource "google_cloud_run_v2_job" "migrate" {
  name                = "${var.service_name}-migrate"
  location            = var.region
  deletion_protection = false

  template {
    template {
      service_account = google_service_account.runtime.email
      max_retries     = 0

      containers {
        image   = var.image
        command = ["alembic", "upgrade", "head"]

        env {
          name = "DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app["DATABASE_URL"].secret_id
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

  depends_on = [
    google_secret_manager_secret_iam_member.runtime_reads_secrets,
    google_project_iam_member.runtime_cloudsql_client,
  ]
}

# --- Outputs ----------------------------------------------------------------------------

output "webhook_url" {
  description = "Set this as the callback URL in the Meta app's WhatsApp configuration."
  value       = "${google_cloud_run_v2_service.app.uri}/webhook"
}

output "runtime_service_account" {
  value = google_service_account.runtime.email
}

output "practice_bucket" {
  description = "Where the doctor uploads prescriptions.yaml and the prescription PDFs."
  value       = google_storage_bucket.practice.name
}
