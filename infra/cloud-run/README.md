# Dashboard and private API on Cloud Run

This Terraform configuration defines two Cloud Run services in one Google Cloud project and region. The API accepts internal traffic and requires Cloud Run IAM authorization. Its service-level Invoker grant is limited to the dashboard's service account. The dashboard targets the API's canonical URL and sends a service ID token alongside the application's review credential. Each runtime identity reads only its own named secrets. Both services scale from zero to a service-level maximum of one instance. [Cloud Run private networking](https://docs.cloud.google.com/run/docs/securing/private-networking) · [Cloud Run service authentication](https://docs.cloud.google.com/run/docs/authenticating/service-to-service)

## Deployment inputs

- Use an existing project with the Cloud Run, Compute Engine, IAM, Secret Manager and Artifact Registry APIs enabled. Supply the two Linux amd64 images from `apps/web` and `services/api` as Artifact Registry references pinned by digest. An image in a different project needs an appropriate reader grant for the deployment project's Cloud Run service agent. [Deploy container images](https://docs.cloud.google.com/run/docs/deploying)
- Select an existing subnet in the services' project and region with Private Google Access. The dashboard routes all egress through this subnet. Check routes to `run.app` and outbound HTTPS to the token endpoint, using Cloud NAT or another approved egress path as needed. The API uses private-range egress for its PostgreSQL connection and needs access to the provider's JWKS URL. [Cloud Run private networking](https://docs.cloud.google.com/run/docs/securing/private-networking) · [Cloud Run with Cloud SQL](https://docs.cloud.google.com/sql/docs/postgres/connect-run)
- Prepare PostgreSQL with the application migrations and separate review and session issuer logins. Supply these and the optional proposal publisher login as DSN secrets pointing to a reachable private address. The database needs the mapped sign-in principals and assigned demo runs. An existing delivery worker is required to complete queued rollbacks.
- Prepare a confidential web sign-in client and store its client secret in Secret Manager. Supply only secret IDs and enabled numeric versions to Terraform. Keep real deployment inputs and Terraform state outside the source tree. [Cloud Run with Secret Manager](https://docs.cloud.google.com/run/docs/configuring/services/secrets)

Copy [deployment.tfvars.example](deployment.tfvars.example) outside the repository and replace its example values. The `dashboard_origin` output uses Cloud Run's deterministic HTTPS URL. Register `review_callback_uri` exactly on the sign-in client. It has this form. [Cloud Run service URLs](https://docs.cloud.google.com/run/docs/triggering/https-request)

```text
https://NAME-dashboard-PROJECT_NUMBER.REGION.run.app/auth/review/callback
```

`dashboard_invokers` grants access to named callers with Cloud Run IAM credentials. For ordinary browser sign-in directly at that URL, `dashboard_public = true` adds public Cloud Run invocation to the dashboard only. Use it when the dashboard is approved for browser exposure. Assigned work still requires application sign-in and scoped review access; sample views and the health route are reachable without application sign-in. [Cloud Run public access](https://docs.cloud.google.com/run/docs/authenticating/public)

## Local verification

Run from the repository root with Terraform 1.11 or later. These checks install the Google provider and exercise a mocked plan with example inputs. The configuration covers the two services and their role bindings. The database, subnet, image publication, sign-in client, secrets and delivery worker have separate lifecycles.

```bash
terraform -chdir=infra/cloud-run init -backend=false
terraform -chdir=infra/cloud-run fmt -check -recursive
terraform -chdir=infra/cloud-run validate
terraform -chdir=infra/cloud-run test
```
