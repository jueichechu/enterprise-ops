# Dashboard and private API on Cloud Run

This Terraform configuration defines two Cloud Run services in one Google Cloud project and region. The API accepts internal traffic and requires Cloud Run IAM authorization. Its service-level Invoker grant is limited to the dashboard's service account. The dashboard targets the API's canonical URL and sends a service ID token alongside the application's review credential. Each runtime identity reads only its own named secrets. Both services scale from zero to a service-level maximum of one instance. [Cloud Run private networking](https://docs.cloud.google.com/run/docs/securing/private-networking) · [Cloud Run service authentication](https://docs.cloud.google.com/run/docs/authenticating/service-to-service)

## Deployment inputs

The [disposable foundation](../cloud-foundation/README.md) prepares the regional subnet, private database and image repository for a time-limited rehearsal.

- Use an existing project with the Cloud Run, Compute Engine, IAM, Secret Manager and Artifact Registry APIs enabled. Supply the two Linux amd64 images from `apps/web` and `services/api` as Artifact Registry references pinned by digest. An image in a different project needs an appropriate reader grant for the deployment project's Cloud Run service agent. [Deploy container images](https://docs.cloud.google.com/run/docs/deploying)
- Select an existing subnet in the services' project and region with Private Google Access. The dashboard routes all egress through this subnet. Check routes to `run.app` and outbound HTTPS to the token endpoint, using Cloud NAT or another approved egress path as needed. The API uses private-range egress for its PostgreSQL connection and needs access to the provider's JWKS URL. [Cloud Run private networking](https://docs.cloud.google.com/run/docs/securing/private-networking) · [Cloud Run with Cloud SQL](https://docs.cloud.google.com/sql/docs/postgres/connect-run)
- Prepare PostgreSQL with the application migrations and separate review and session issuer logins. Supply these and the optional proposal publisher login as DSN secrets pointing to a reachable private address. The database needs the mapped sign-in principals and assigned demo runs. An existing delivery worker is required to complete queued rollbacks.
- Prepare a confidential web sign-in client and store its client secret in Secret Manager. Supply only secret IDs and enabled numeric versions to Terraform. Keep real deployment inputs and Terraform state outside the source tree. [Cloud Run with Secret Manager](https://docs.cloud.google.com/run/docs/configuring/services/secrets)

Save a copy of the [example variable file](deployment.tfvars.json.example) as `deployment.tfvars.json` outside the repository and replace its example values. Use it with Terraform's `-var-file` option and the preflight command below. The `dashboard_origin` output uses Cloud Run's deterministic HTTPS URL. Register `review_callback_uri` exactly on the sign-in client. It has this form. [Cloud Run service URLs](https://docs.cloud.google.com/run/docs/triggering/https-request)

```text
https://NAME-dashboard-PROJECT_NUMBER.REGION.run.app/auth/review/callback
```

`dashboard_invokers` grants access to named callers with Cloud Run IAM credentials. For ordinary browser sign-in directly at that URL, `dashboard_public = true` adds public Cloud Run invocation to the dashboard only. Use it when the dashboard is approved for browser exposure. Assigned work still requires application sign-in and scoped review access; sample views and the health route are reachable without application sign-in. [Cloud Run public access](https://docs.cloud.google.com/run/docs/authenticating/public)

## Read-only deployment preflight

Run from the repository root with Python 3.10+ and an authenticated `gcloud` session that can read deployment metadata. Start with the project inventory, then check the selected inputs once you have a deployment variable file. Use a freshly downloaded Google Web application client export kept outside the repository.

```bash
python3 infra/cloud-run/preflight.py --project PROJECT_ID --region REGION
python3 infra/cloud-run/preflight.py \
  --vars /private/path/deployment.tfvars.json \
  --oauth-client /private/path/google-web-client.json
```

The preflight reports disabled APIs, checks Private Google Access and the `/26` minimum subnet size, finds both pinned image versions, and checks whether the named secret versions are enabled. It compares the exact callback with the supplied client export. It reads Secret Manager metadata without accessing secret payloads. [Direct VPC subnet sizing](https://docs.cloud.google.com/run/docs/configuring/vpc-direct-vpc#ip_address_allocation) · [Secret version metadata](https://docs.cloud.google.com/sdk/gcloud/reference/secrets/versions/describe)

With the API dependencies installed, run the PostgreSQL preflight from a host that can reach the database. Set `ENTERPRISEOPS_APPROVALS_DSN` and `ENTERPRISEOPS_SESSION_ISSUER_DSN` in that process's environment. Include `ENTERPRISEOPS_PROPOSALS_DSN` if the deployment enables replacement proposals. The probe uses read-only transactions to check the migration `0009` schema marker, separate logins, and selected effective grants and denials without printing connection details.

```bash
cd services/api
python -m enterpriseops_api.db_preflight
```

Before using the deployed dashboard for a review, verify subnet egress to the token endpoint, PostgreSQL reachability from Cloud Run, and a browser sign-in with an assigned reviewer.

## Local verification

Run from the repository root with Terraform 1.11 or later. These checks install the Google provider and exercise a mocked plan with example inputs. The configuration covers the two services and their role bindings. The database, subnet, image publication, sign-in client, secrets and delivery worker have separate lifecycles.

```bash
terraform -chdir=infra/cloud-run init -backend=false
terraform -chdir=infra/cloud-run fmt -check -recursive
terraform -chdir=infra/cloud-run validate
terraform -chdir=infra/cloud-run test
```


### Private incident runtimes

The optional `incident_runtime` input takes digest-pinned `supervisor_image` and `specialist_image`, numbered secret references for `service_key` and `checkpoint_dsn`, and named service-account `invokers`. Build both from the repository root with `docker build -f services/supervisor/Dockerfile .` and `docker build -f services/incident/Dockerfile .`. Initialize the dedicated checkpoint database with `python -m enterpriseops_incident.incident_runtime setup`; apply migration 0011 and provision the run-scoped delegation grant in the business database.

From the internal network, POST to `{supervisor_uri}/runs/{run_id}/actions/{action_id}/observations/{operation_id}`. Send the Cloud Run ID token for that origin in `X-Serverless-Authorization` and the scoped run session in `Authorization`. Reuse the operation ID when retrying. Both runtimes invoke the private business API; only the specialist reads the checkpoint secret.

For managed checkpoint setup, supply `checkpoint_initializer` with the existing database name, its unprivileged specialist login (`runtime_role`) and a separate numbered `owner_dsn` secret. Both DSNs must use the dedicated database and its public schema. After applying the configuration, execute the `<name_prefix>-ck-init` job once before sending observations. It serializes migrations and grants the specialist read/write access to the three checkpoint data tables. Rerunning the job preserves existing threads.

For a private browser rehearsal, set `dashboard_proxy_port` to the registered localhost callback port and grant the tester dashboard invocation. Run `python3 infra/cloud-run/dashboard_proxy.py --project PROJECT --region REGION --service SERVICE --port 3001`, then visit `http://localhost:3001/incidents`. The helper preserves the browser origin for signed-in form submissions through the IAM proxy.
