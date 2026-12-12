mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "123456789012" }
  }

  mock_data "google_compute_subnetwork" {
    defaults = {
      private_ip_google_access = true
      ip_cidr_range            = "10.100.0.0/24"
    }
  }
}

variables {
  project_id  = "example-ops-dev"
  region      = "us-west1"
  subnet_name = "cloud-run-west"

  images = {
    dashboard = "us-west1-docker.pkg.dev/example-ops-dev/containers/dashboard@sha256:1111111111111111111111111111111111111111111111111111111111111111"
    api       = "us-west1-docker.pkg.dev/example-ops-dev/containers/api@sha256:2222222222222222222222222222222222222222222222222222222222222222"
  }

  oidc = {
    issuer            = "https://accounts.google.com"
    client_id         = "example-client.apps.googleusercontent.com"
    authorization_url = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url         = "https://oauth2.googleapis.com/token"
    jwks_url          = "https://www.googleapis.com/oauth2/v3/certs"
  }

  secrets = {
    oidc_client = { secret = "dashboard-oidc-client", version = "3" }
    approvals   = { secret = "api-approvals-dsn", version = "4" }
    issuer      = { secret = "api-issuer-dsn", version = "5" }
    proposals   = { secret = "api-proposals-dsn", version = "6" }
  }

  dashboard_invokers = ["user:operator@example.com"]
}

override_resource {
  target          = google_cloud_run_v2_service.api
  override_during = plan
  values          = { uri = "https://enterpriseops-api-example-uw.a.run.app" }
}

override_resource {
  target          = google_service_account.dashboard
  override_during = plan
  values = {
    email  = "enterpriseops-dashboard@example-ops-dev.iam.gserviceaccount.com"
    member = "serviceAccount:enterpriseops-dashboard@example-ops-dev.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.api
  override_during = plan
  values = {
    email  = "enterpriseops-api@example-ops-dev.iam.gserviceaccount.com"
    member = "serviceAccount:enterpriseops-api@example-ops-dev.iam.gserviceaccount.com"
  }
}

run "private_api_and_dashboard_sign_in" {
  command = plan

  assert {
    condition = (
      google_cloud_run_v2_service.api.ingress == "INGRESS_TRAFFIC_INTERNAL_ONLY" &&
      !google_cloud_run_v2_service.api.invoker_iam_disabled &&
      google_cloud_run_v2_service_iam_member.api_dashboard_invoker.role == "roles/run.invoker" &&
      google_cloud_run_v2_service_iam_member.api_dashboard_invoker.name == google_cloud_run_v2_service.api.name &&
      google_cloud_run_v2_service_iam_member.api_dashboard_invoker.member == google_service_account.dashboard.member &&
      toset(keys(google_cloud_run_v2_service_iam_member.dashboard_invokers)) == var.dashboard_invokers
    )
    error_message = "The API needs private ingress and dashboard-only invocation. The dashboard defaults to named callers."
  }

  assert {
    condition = (
      google_cloud_run_v2_service.dashboard.template[0].vpc_access[0].egress == "ALL_TRAFFIC" &&
      google_cloud_run_v2_service.api.template[0].vpc_access[0].egress == "PRIVATE_RANGES_ONLY" &&
      google_cloud_run_v2_service.dashboard.template[0].service_account == google_service_account.dashboard.email &&
      google_cloud_run_v2_service.api.template[0].service_account == google_service_account.api.email &&
      google_cloud_run_v2_service.dashboard.scaling[0].max_instance_count == 1 &&
      google_cloud_run_v2_service.api.scaling[0].max_instance_count == 1
    )
    error_message = "The services need distinct runtime identities, VPC egress and per-service instance limits."
  }

  assert {
    condition = (
      output.review_callback_uri == "https://enterpriseops-dashboard-123456789012.us-west1.run.app/auth/review/callback" &&
      { for env in google_cloud_run_v2_service.dashboard.template[0].containers[0].env : env.name => env.value if env.name == "ENTERPRISEOPS_API_URL" || env.name == "ENTERPRISEOPS_API_AUTH" || env.name == "ENTERPRISEOPS_WEB_ORIGIN" } == {
        ENTERPRISEOPS_API_URL    = google_cloud_run_v2_service.api.uri
        ENTERPRISEOPS_API_AUTH   = "cloud-run"
        ENTERPRISEOPS_WEB_ORIGIN = output.dashboard_origin
      }
    )
    error_message = "The dashboard needs its registered callback origin and the API's canonical token audience."
  }

  assert {
    condition = (
      google_secret_manager_secret_iam_member.dashboard.member == google_service_account.dashboard.member &&
      google_secret_manager_secret_iam_member.dashboard.secret_id == var.secrets.oidc_client.secret &&
      alltrue([for grant in google_secret_manager_secret_iam_member.api : grant.member == google_service_account.api.member]) &&
      toset([for grant in google_secret_manager_secret_iam_member.api : grant.secret_id]) == toset([var.secrets.approvals.secret, var.secrets.issuer.secret, var.secrets.proposals.secret]) &&
      { for env in google_cloud_run_v2_service.api.template[0].containers[0].env : env.name => env.value_source[0].secret_key_ref[0].version if length(env.value_source) > 0 } == {
        ENTERPRISEOPS_APPROVALS_DSN      = "4"
        ENTERPRISEOPS_SESSION_ISSUER_DSN = "5"
        ENTERPRISEOPS_PROPOSALS_DSN      = "6"
      }
    )
    error_message = "The services need separate secret grants and the API must pin the database secret versions."
  }
}

run "browser_access_only_changes_dashboard" {
  command = plan

  variables {
    dashboard_public = true
  }

  assert {
    condition = (
      google_cloud_run_v2_service_iam_member.dashboard_invokers["allUsers"].name == google_cloud_run_v2_service.dashboard.name &&
      google_cloud_run_v2_service.api.ingress == "INGRESS_TRAFFIC_INTERNAL_ONLY" &&
      !google_cloud_run_v2_service.api.invoker_iam_disabled &&
      google_cloud_run_v2_service_iam_member.api_dashboard_invoker.member == google_service_account.dashboard.member
    )
    error_message = "Browser access must only create a public Invoker grant for the dashboard."
  }
}

run "reject_subnet_without_private_google_access" {
  command = plan

  override_data {
    target = data.google_compute_subnetwork.services
    values = { private_ip_google_access = false }
  }

  expect_failures = [google_cloud_run_v2_service.dashboard]
}

run "private_incident_runtime" {
  command = plan

  variables {
    dashboard_proxy_port = 3001
    checkpoint_initializer = {
      database     = "incident_checkpoints"
      runtime_role = "incident_writer"
      owner_dsn    = { secret = "checkpoint-owner", version = "2" }
    }
    incident_runtime = {
      tool_model       = { location = "global", id = "gemini-3.1-flash-lite" }
      supervisor_image = "us-west1-docker.pkg.dev/example-ops-dev/containers/supervisor@sha256:3333333333333333333333333333333333333333333333333333333333333333"
      specialist_image = "us-west1-docker.pkg.dev/example-ops-dev/containers/incident@sha256:4444444444444444444444444444444444444444444444444444444444444444"
      service_key      = { secret = "incident-service-key", version = "1" }
      checkpoint_dsn   = { secret = "incident-checkpoints", version = "1" }
      invokers         = ["serviceAccount:caller@example-ops-dev.iam.gserviceaccount.com"]
    }
  }

  assert {
    condition = (
      output.review_callback_uri == "http://localhost:3001/auth/review/callback" &&
      toset(google_project_iam_custom_role.tool_inference[0].permissions) == toset(["aiplatform.endpoints.predict"]) &&
      google_project_iam_member.api_tool_inference[0].member == google_service_account.api.member &&
      one([for e in google_cloud_run_v2_service.api.template[0].containers[0].env : e.value if e.name == "ENTERPRISEOPS_SUMMARY_TARGET"]) ==
      "projects/example-ops-dev/locations/global/publishers/google/models/gemini-3.1-flash-lite"
    )
    error_message = "Only the API identity needs prediction permission and the operator-selected target."
  }

  assert {
    condition = (
      google_cloud_run_v2_job.checkpoint_init[0].template[0].task_count == 1 &&
      google_cloud_run_v2_job.checkpoint_init[0].template[0].template[0].max_retries == 0 &&
      google_cloud_run_v2_job.checkpoint_init[0].template[0].template[0].containers[0].image == var.incident_runtime.specialist_image &&
      one(google_cloud_run_v2_job.checkpoint_init[0].template[0].template[0].containers[0].env).value_source[0].secret_key_ref[0].version == "2" &&
      google_secret_manager_secret_iam_member.checkpoint_init[0].secret_id == var.checkpoint_initializer.owner_dsn.secret
    )
    error_message = "Use the specialist image, an isolated numbered owner credential and one initialization task."
  }

  assert {
    condition = (
      toset(keys(google_cloud_run_v2_service_iam_member.runtime_api_invokers)) == toset(["supervisor", "specialist"]) &&
      length(google_cloud_run_v2_service_iam_member.specialist_invoker) == 1 &&
      toset(keys(google_cloud_run_v2_service_iam_member.supervisor_invoker)) == var.incident_runtime.invokers
    )
    error_message = "Only named runtime identities should receive invocation grants."
  }
}

run "runtime_secret_isolation" {
  command = plan
  module { source = "./modules/private-runtime" }
  variables {
    name                = "test-sup"
    subnet              = "cloud-run-west"
    image               = "example"
    env                 = { ENTERPRISEOPS_RUNTIME_AUTH = "cloud-run" }
    secrets             = { ENTERPRISEOPS_SPECIALIST_KEY = { secret = "service-key", version = "3" } }
    deletion_protection = false
  }
  assert {
    condition = (
      google_cloud_run_v2_service.runtime.ingress == "INGRESS_TRAFFIC_INTERNAL_ONLY" &&
      !google_cloud_run_v2_service.runtime.invoker_iam_disabled &&
      google_cloud_run_v2_service.runtime.template[0].vpc_access[0].egress == "ALL_TRAFFIC" &&
      google_cloud_run_v2_service.runtime.scaling[0].max_instance_count == 1 &&
      keys(google_secret_manager_secret_iam_member.runtime) == ["ENTERPRISEOPS_SPECIALIST_KEY"] &&
      google_secret_manager_secret_iam_member.runtime["ENTERPRISEOPS_SPECIALIST_KEY"].secret_id == "service-key"
    )
    error_message = "Runtime services require internal ingress and grants scoped to the selected secrets."
  }
}
