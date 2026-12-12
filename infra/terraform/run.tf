# Created in the second apply (deploy_run = true), once the image and the
# internal load balancer IPs for the telemetry backends exist.

locals {
  strong_model = var.gemini_strong_model != "" ? var.gemini_strong_model : var.gemini_model
  secret_env = {
    GEMINI_API_KEY    = "gemini-api-key"
    WEBHOOK_TOKEN     = "webhook-token"
    APPROVER_PASSWORD = "approver-password"
    DATABASE_URL      = "database-url"
  }
}

resource "google_cloud_run_v2_service" "agent" {
  count               = var.deploy_run ? 1 : 0
  name                = "incidentpilot"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL" # app-level auth: webhook token + approver password
  deletion_protection = false

  template {
    service_account = google_service_account.agent.email
    timeout         = "900s"

    scaling {
      min_instance_count = 1 # investigations run in the background after the webhook returns
      max_instance_count = 1 # one investigation at a time; the in-process lock assumes one instance
    }

    vpc_access {
      network_interfaces {
        network    = "default"
        subnetwork = "default"
      }
      egress = "PRIVATE_RANGES_ONLY" # reach the internal load balancers in the cluster's VPC
    }

    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.main.connection_name]
      }
    }

    volumes {
      name = "reader"
      secret {
        secret = google_secret_manager_secret.s["reader-kubeconfig"].secret_id
        items {
          version = "latest"
          path    = "kubeconfig"
        }
      }
    }

    containers {
      image = var.image

      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = false # keep CPU between requests for background investigations
      }

      env {
        name  = "GEMINI_MODEL"
        value = var.gemini_model
      }
      env {
        name  = "GEMINI_STRONG_MODEL"
        value = local.strong_model
      }
      env {
        name  = "TRACE_EXPORTER"
        value = "gcp"
      }
      env {
        name  = "READER_KUBECONFIG"
        value = "/secrets/reader/kubeconfig"
      }
      env {
        name  = "PROMETHEUS_URL"
        value = "http://${var.backend_ips.prometheus}:9090"
      }
      env {
        name  = "ALERTMANAGER_URL"
        value = "http://${var.backend_ips.alertmanager}:9093"
      }
      env {
        name  = "LOKI_URL"
        value = "http://${var.backend_ips.loki}:3100"
      }
      env {
        name  = "JAEGER_URL"
        value = "http://${var.backend_ips.jaeger}:16686"
      }

      dynamic "env" {
        for_each = local.secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s[env.value].secret_id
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
        name       = "reader"
        mount_path = "/secrets/reader"
      }
    }
  }

  depends_on = [google_secret_manager_secret_iam_member.agent, google_project_iam_member.agent_roles]
}

resource "google_cloud_run_v2_service_iam_member" "public" {
  count    = var.deploy_run ? 1 : 0
  name     = google_cloud_run_v2_service.agent[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers" # Alertmanager can't mint Google ID tokens; the app checks its own credentials
}

# The executor: run once per approved proposal, by a human:
#   gcloud run jobs execute incidentpilot-executor --region REGION --args=<proposal-id>          (dry run)
#   gcloud run jobs execute incidentpilot-executor --region REGION --args=<proposal-id>,--live
resource "google_cloud_run_v2_job" "executor" {
  count               = var.deploy_run ? 1 : 0
  name                = "incidentpilot-executor"
  location            = var.region
  deletion_protection = false

  template {
    template {
      service_account = google_service_account.executor.email
      max_retries     = 0
      timeout         = "120s"

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.main.connection_name]
        }
      }
      volumes {
        name = "executor"
        secret {
          secret = google_secret_manager_secret.s["executor-kubeconfig"].secret_id
          items {
            version = "latest"
            path    = "kubeconfig"
          }
        }
      }

      containers {
        image   = var.image
        command = ["python", "-m", "incidentpilot.executor"]

        env {
          name  = "EXECUTOR_KUBECONFIG"
          value = "/secrets/executor/kubeconfig"
        }
        env {
          name  = "EXECUTOR_ACTOR"
          value = "cloud-run-job"
        }
        env {
          name = "DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s["database-url"].secret_id
              version = "latest"
            }
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
        volume_mounts {
          name       = "executor"
          mount_path = "/secrets/executor"
        }
      }
    }
  }

  depends_on = [google_secret_manager_secret_iam_member.executor, google_project_iam_member.executor_sql]
}
