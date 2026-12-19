import assert from "node:assert/strict";
import test from "node:test";
import postgres from "postgres";
import { visitorConnection } from "../src/lib/visitor-database.ts";

test("Neon uses verified TLS and does not forward libpq flags to PostgreSQL", async () => {
  const host = "ep-test-123.us-west-2.aws.neon.tech";
  const conn = visitorConnection(`postgresql://visitor:example@${host}/visitor?sslmode=require&channel_binding=require`);
  const sql = postgres(conn.url, conn.options);
  try {
    assert.equal(sql.options.host[0], host);
    assert.deepEqual(sql.options.ssl, { rejectUnauthorized: true, servername: host });
    assert.equal(sql.options.connection.channel_binding, undefined);
  } finally {
    await sql.end();
  }
});

test("rejects invalid connector names, pooled and unrelated remote endpoints", () => {
  assert.throws(() => visitorConnection("postgres://localhost/visitor", "bad"));
  for (const host of ["ep-test-pooler.us-west-2.aws.neon.tech", "ep-test.aws.neon.tech.example.org"]) {
    assert.throws(() => visitorConnection(`postgres://visitor:example@${host}/visitor`));
  }
});

test("Cloud SQL keeps the mounted socket and local tests keep loopback", () => {
  const url = "postgres://visitor@127.0.0.1/visitor";
  assert.deepEqual(visitorConnection(url).options, {});
  assert.equal(visitorConnection(url, "enterpriseops-dev:us-west1:visitor").options.path,
    "/cloudsql/enterpriseops-dev:us-west1:visitor/.s.PGSQL.5432");
});
