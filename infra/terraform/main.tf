# IncidentPilot on GCP:
#   GKE Standard (Chaos Mesh needs privileged pods, so not Autopilot)
#   Artifact Registry for the image
#   Secret Manager for every credential (values added by scripts, not stored in code)
#   Cloud SQL Postgres for proposals + audit log
#   Cloud Run service (webhook + approval page) and Cloud Run job (executor)
# Two service accounts: the agent can read secrets it needs and write traces;
# only the executor can read the executor kubeconfig.

locals {
  apis = [
    "artifactregistry.googleapis.com", "cloudbuild.googleapis.com", "cloudtrace.googleapis.com",
    "compute.googleapis.com", "container.googleapis.com", "iam.googleapis.com", "run.googleapis.com",
    "secretmanager.googleapis.com", "sqladmin.googleapis.com",
  ]
}

resource "google_project_service" "apis" {
  for_each           = toset(local.apis)
  service            = each.value
  disable_on_destroy = false
}

resource "random_id" "suffix" {
  byte_length = 3
}

# --- GKE ----------------------------------------------------------------------

resource "google_container_cluster" "main" {
  name                     = var.cluster_name
  location                 = var.zone
  remove_default_node_pool = true
  initial_node_count       = 1
  deletion_protection      = false
  networking_mode          = "VPC_NATIVE"
  ip_allocation_policy {}

  release_channel {
    channel = "REGULAR"
  }

  depends_on = [google_project_service.apis]
}

resource "google_container_node_pool" "main" {
  name       = "main"
  cluster    = google_container_cluster.main.id
  location   = var.zone
  node_count = var.node_count

  node_config {
    machine_type = var.node_machine_type
    disk_size_gb = 50
    oauth_scopes = ["https://www.googleapis.com/auth/cloud-platform"]
  }
}

# --- Artifact Registry ---------------------------------------------------------

resource "google_artifact_registry_repository" "images" {
  repository_id = "incidentpilot"
  location      = var.region
  format        = "DOCKER"
  depends_on    = [google_project_service.apis]
}

# --- Secrets (containers only; versions are added by scripts/gke-up.sh) --------

locals {
  secrets = ["gemini-api-key", "reader-kubeconfig", "executor-kubeconfig", "webhook-token",
  "approver-password", "database-url"]
}

resource "google_secret_manager_secret" "s" {
  for_each  = toset(local.secrets)
  secret_id = "incidentpilot-${each.value}"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "random_password" "webhook" {
  length  = 40
  special = false
}

resource "random_password" "approver" {
  length  = 20
  special = false
}

resource "google_secret_manager_secret_version" "webhook" {
  secret      = google_secret_manager_secret.s["webhook-token"].id
  secret_data = random_password.webhook.result
}

resource "google_secret_manager_secret_version" "approver" {
  secret      = google_secret_manager_secret.s["approver-password"].id
  secret_data = random_password.approver.result
}

# --- Cloud SQL ------------------------------------------------------------------

resource "random_password" "db" {
  length  = 24
  special = false
}

resource "google_sql_database_instance" "main" {
  name                = "incidentpilot-${random_id.suffix.hex}"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = false

  settings {
    tier    = "db-f1-micro"
    edition = "ENTERPRISE" # PostgreSQL 16 defaults to Enterprise Plus, which has no shared-core tiers
  }
  depends_on = [google_project_service.apis]
}

resource "google_sql_database" "app" {
  name     = "incidentpilot"
  instance = google_sql_database_instance.main.name
}

resource "google_sql_user" "app" {
  name     = "incidentpilot"
  instance = google_sql_database_instance.main.name
  password = random_password.db.result
}

resource "google_secret_manager_secret_version" "database_url" {
  secret = google_secret_manager_secret.s["database-url"].id
  secret_data = join("", [
    "postgresql+psycopg://incidentpilot:", random_password.db.result,
    "@/incidentpilot?host=/cloudsql/", google_sql_database_instance.main.connection_name,
  ])
}

# --- Service accounts --------------------------------------------------------------

resource "google_service_account" "agent" {
  account_id   = "incidentpilot-agent"
  display_name = "IncidentPilot agent service (reads telemetry, proposes, never executes)"
}

resource "google_service_account" "executor" {
  account_id   = "incidentpilot-executor"
  display_name = "IncidentPilot executor job (runs approved actions only)"
}

locals {
  agent_secrets    = ["gemini-api-key", "reader-kubeconfig", "webhook-token", "approver-password", "database-url"]
  executor_secrets = ["executor-kubeconfig", "database-url"]
}

resource "google_secret_manager_secret_iam_member" "agent" {
  for_each  = toset(local.agent_secrets)
  secret_id = google_secret_manager_secret.s[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_secret_manager_secret_iam_member" "executor" {
  for_each  = toset(local.executor_secrets)
  secret_id = google_secret_manager_secret.s[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.executor.email}"
}

resource "google_project_iam_member" "agent_roles" {
  for_each = toset(["roles/cloudsql.client", "roles/cloudtrace.agent"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_project_iam_member" "executor_sql" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.executor.email}"
}
