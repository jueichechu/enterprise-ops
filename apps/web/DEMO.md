# Visitor simulator

Use a dedicated PostgreSQL database and a separate web deployment without private API or sign-in settings. Run `demo.sql` once as owner, grant `enterpriseops_visitor` to the application login, and set these server variables.

- `ENTERPRISEOPS_PUBLIC_DEMO=1`
- `ENTERPRISEOPS_DEMO_DATABASE` with the application connection URL
- `ENTERPRISEOPS_WEB_ORIGIN` with the exact HTTPS origin, or `http://127.0.0.1:3001` locally

On Cloud Run, pin the application URL to a Secret Manager version. With Neon, use the direct endpoint (pooling off), leave `ENTERPRISEOPS_CLOUD_SQL_INSTANCE` unset and use a restricted login created via SQL. Never deploy the database owner URL. The driver verifies the server certificate and hostname.

For Cloud SQL instead, attach the instance and set `ENTERPRISEOPS_CLOUD_SQL_INSTANCE` to its `project:region:instance` name. Grant the runtime identity Cloud SQL Client and access to the application URL in Secret Manager. Use a PostgreSQL URL with localhost as the placeholder host. The driver connects through the mounted Unix socket. Require Cloud SQL connectors and leave authorized networks empty.

Run `npm ci`, `npm run build`, then `npm start`. As owner, run `UPDATE demo_control SET enabled=true` to admit visitors. Set it to false to pause. Recorded runs remain available under Agent Runs.

Anonymous sessions expire after 30 minutes. The server admits 20 requests per session and 120 globally per minute, with 500 new sessions and changes combined per UTC day. These limits apply to simulator operations. Set hosting limits separately. The simulator makes no inference calls. It checks synthetic data and changes only the visitor's simulated release.

Run `DEMO_TEST_ORIGIN=http://127.0.0.1:3001 npm test` against an isolated local instance to check stale approvals and visitor isolation.
