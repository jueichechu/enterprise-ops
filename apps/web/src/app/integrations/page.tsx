import { Integrations } from "./integrations";

export default function Page() {
  return <Integrations cloudSql={Boolean(process.env.ENTERPRISEOPS_CLOUD_SQL_INSTANCE)} />;
}
