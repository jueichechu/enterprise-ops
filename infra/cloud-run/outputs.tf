output "dashboard_origin" {
  description = "Origin to use for dashboard browser access and sign-in."
  value       = local.dashboard_origin
}

output "review_callback_uri" {
  description = "Exact redirect URI to register on the dashboard sign-in client."
  value       = "${local.dashboard_origin}/auth/review/callback"
}

output "private_api_url" {
  description = "Canonical Cloud Run URL and service token audience for the private API."
  value       = google_cloud_run_v2_service.api.uri
}
