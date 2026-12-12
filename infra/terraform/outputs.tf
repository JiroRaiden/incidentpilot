output "cluster_name" {
  value = google_container_cluster.main.name
}

output "zone" {
  value = var.zone
}

output "image_repo" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "service_url" {
  value = var.deploy_run ? google_cloud_run_v2_service.agent[0].uri : ""
}

output "secret_ids" {
  value = { for k, s in google_secret_manager_secret.s : k => s.secret_id }
}

output "webhook_token" {
  value     = random_password.webhook.result
  sensitive = true
}

output "approver_password" {
  value     = random_password.approver.result
  sensitive = true
}
