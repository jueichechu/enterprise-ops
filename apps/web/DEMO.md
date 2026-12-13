# Visitor simulator

Use a dedicated PostgreSQL database and a separate web deployment without private API or sign-in settings. Run `demo.sql` once as owner, grant `enterpriseops_visitor` to the application login, and set these server variables.

- `ENTERPRISEOPS_PUBLIC_DEMO=1`
- `ENTERPRISEOPS_DEMO_DATABASE` with the application connection URL
- `ENTERPRISEOPS_WEB_ORIGIN` with the exact HTTPS origin, or `http://127.0.0.1:3001` locally

Run `npm ci`, `npm run build`, then `npm start`. As owner, run `UPDATE demo_control SET enabled=true` to admit visitors. Set it to false to pause. Recorded runs remain available under Agent Runs.

Anonymous sessions expire after 30 minutes. The server admits 20 requests per session and 120 globally per minute, with 500 new sessions and changes combined per UTC day. These limits apply to simulator operations. Set hosting limits separately. The simulator makes no inference calls. It checks synthetic data and changes only the visitor's simulated release.

Run `DEMO_TEST_ORIGIN=http://127.0.0.1:3001 npm test` against an isolated local instance to check stale approvals and visitor isolation.
