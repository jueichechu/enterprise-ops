# Disposable Google Cloud rehearsal foundation

This configuration provides a regional subnet with Private Google Access for the [Cloud Run services](../cloud-run/README.md), one Cloud NAT address for dashboard egress, a private Cloud SQL PostgreSQL instance, and a Docker repository. PostgreSQL uses a regional Private Service Connect endpoint and enforces TLS. The database uses fixed 10 GB storage, with backup retention and deletion protection disabled for the disposable synthetic rehearsal. Secret Manager resources contain metadata only. [Cloud Run Direct VPC egress](https://docs.cloud.google.com/run/docs/configuring/vpc-direct-vpc) · [Cloud SQL Private Service Connect](https://docs.cloud.google.com/sql/docs/postgres/configure-private-service-connect)

## Local verification

From the repository root, run the following with Terraform 1.11 or later. The plans use a mocked provider.

```bash
terraform -chdir=infra/cloud-foundation init -backend=false -lockfile=readonly
terraform -chdir=infra/cloud-foundation fmt -check -recursive
terraform -chdir=infra/cloud-foundation validate
terraform -chdir=infra/cloud-foundation test
```

## Rehearsal sequence

1. Use a new `run_name` and separate state outside the source tree for each rehearsal. Confirm project billing, regional quotas and permission for the rehearsal window before applying. Enable Compute Engine, Cloud SQL Admin, Service Directory and Secret Manager in the selected project when needed, along with the Cloud Run, IAM and Artifact Registry prerequisites. Set a fresh administrator password through `TF_VAR_database_admin_password` in the execution environment. Terraform sends the value through a write-only argument and omits it from saved plans and state. [Terraform write-only arguments](https://developer.hashicorp.com/terraform/language/resources/ephemeral/write-only)
2. Apply the foundation with `initializer_image` unset. Wait for `postgres.psc_status` to reach `ACCEPTED` before making private database connections. Build Linux amd64 images for the dashboard, API and initializer. Build the API from the repository root with `docker buildx build --platform linux/amd64 -f services/api/Dockerfile .`. Add `--target rehearsal-database` for the initializer and publish all three images to the foundation's `image_repository`. Record their digests.
3. Add the first version of each secret outside Terraform. The `db-admin`, `db-approvals` and `db-issuer` secrets contain libpq connection strings for the foundation's `postgres` host, port and database. Use the PostgreSQL `postgres`, `demo_review` and `demo_identity` logins, respectively, with `sslmode=require` and separate generated passwords. The `review-subject` secret contains the Google subject authorized for the synthetic run. The `oidc-client` secret contains the confidential web client secret. Keep the administrator DSN and subject available only to the initializer identity.
4. Apply with the initializer image digest. This creates a one-task Cloud Run job with no retries and a three-minute timeout. Execute it once. It loads the migrations and login grants in one transaction, seeds one assigned Northstar investigation, and runs the database preflight. A repeat on a committed database checks the runtime logins without adding another investigation.
5. Run the [metadata preflight](../cloud-run/README.md#read-only-deployment-preflight) and deploy the dashboard and internal API with the foundation outputs, the two service images by digest, and the enabled secret versions. Use `deletion_protection = false` for the disposable Cloud Run services. Register the exact callback on the rehearsal's web client before attempting browser sign-in. Check that the assigned reviewer can open the synthetic investigation and a direct unauthenticated request cannot reach the internal API.

## Teardown

Use the same project, region, variable files and recorded states. Remove app services and their bindings first, then any temporary build resources and the foundation. The foundation removes the initializer job and its role grants before the private database endpoint and credentials. Confirm live absence of both services, the job, the database, forwarding rule, NAT, reserved addresses, subnet, VPC, image repository, and per-run secrets. Remove the hosted callback if it was added to a pre-existing client. Project-level API enablement and provider-managed logs may persist.

Cloud Run can keep an internal address reservation for one to two hours after its services or jobs are deleted. If that reservation blocks subnet deletion, verify that the database, NAT, and other temporary resources are gone, then retry subnet and VPC deletion after Cloud Run releases the address. [Cloud Run subnet deletion](https://docs.cloud.google.com/run/docs/configuring/vpc-direct-vpc#ip_address_allocation)

With `incident_rehearsal = true`, destroy the whole temporary foundation. Terraform leaves the checkpoint database to be removed with its parent instance because the checkpoint login owns it. Disabling the option alone leaves that database in place.
