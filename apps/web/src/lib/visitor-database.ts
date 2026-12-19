// Only the Cloud SQL connector and the local test server can use plaintext sockets.
export function visitorConnection(url: string, instance: string | undefined) {
  if (instance !== undefined) {
    if (!/^[a-z][a-z0-9-]{4,28}[a-z0-9]:[a-z]+-[a-z0-9]+[0-9]:[a-z][a-z0-9-]{0,96}$/.test(instance)) {
      throw new Error("Invalid Cloud SQL instance");
    }
    return { url, options: { path: `/cloudsql/${instance}/.s.PGSQL.5432` } };
  }

  const db = new URL(url);
  if (!["postgres:", "postgresql:"].includes(db.protocol)) throw new Error("Invalid database protocol");
  if (["localhost", "127.0.0.1", "[::1]"].includes(db.hostname)) {
    return { url, options: {} };
  }
  if (!/^ep-[a-z0-9-]+\.[a-z0-9.-]+\.neon\.tech$/.test(db.hostname) ||
      db.hostname.split(".")[0].endsWith("-pooler") || !db.username || !db.password) {
    throw new Error("Expected a direct Neon connection");
  }
  // postgres.js treats sslmode=require as unverified TLS. Pin verified TLS here
  // and keep libpq-only query parameters out of the server startup packet.
  db.search = "";
  return { url: db.href, options: { ssl: { rejectUnauthorized: true, servername: db.hostname } } };
}
