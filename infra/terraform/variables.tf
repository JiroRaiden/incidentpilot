variable "project_id" {
  type        = string
  description = "GCP project to deploy into"
}

variable "region" {
  type    = string
  default = "asia-south1"
}

variable "zone" {
  type    = string
  default = "asia-south1-a"
}

variable "cluster_name" {
  type    = string
  default = "incidentpilot"
}

variable "node_machine_type" {
  type    = string
  default = "e2-standard-4" # 4 vCPU / 16 GB; 2 nodes fit the app, the stack and Chaos Mesh
}

variable "node_count" {
  type    = number
  default = 2
}

variable "gemini_model" {
  type        = string
  description = "Exact model id (no -latest alias), same as in your evaluation"
}

variable "gemini_strong_model" {
  type    = string
  default = ""
}

# Phase 2 of the deploy (scripts/gke-up.sh sets these after the cluster exists).
variable "deploy_run" {
  type        = bool
  default     = false
  description = "Create the Cloud Run service and executor job (needs image + backend IPs)"
}

variable "image" {
  type    = string
  default = ""
}

variable "backend_ips" {
  type = object({
    prometheus   = string
    alertmanager = string
    loki         = string
    jaeger       = string
  })
  default = { prometheus = "", alertmanager = "", loki = "", jaeger = "" }
}
