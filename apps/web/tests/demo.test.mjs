import assert from "node:assert/strict";
import test from "node:test";

const origin = process.env.DEMO_TEST_ORIGIN;

test("isolated demo decisions survive reload and stale tabs cannot approve", { skip: !origin }, async () => {
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  const send = async (body, cookie = "", source = origin) => {
    const res = await fetch(origin + "/demo", {
      method: "POST", headers: { Origin: source, "Content-Type": "application/json", Cookie: cookie },
      body: JSON.stringify(body),
    });
    return { status: res.status, cookie: res.headers.get("set-cookie")?.split(";")[0], ...await res.json() };
  };
  const open = { type: "open" };
  assert.equal((await send(open, "", "https://example.org")).status, 403);
  assert.equal((await send({ ...open, admin: true })).status, 400);
  const a = await send(open);
  const b = await send(open);
  assert.equal(a.status, 200);
  assert.equal(b.status, 200);
  assert.notEqual(a.cookie, b.cookie);
  const customerId = a.state.selectedCustomer;
  const start = a.state.scenarios[customerId];
  const { proposal } = start.fixture.investigation;
  const approve = { type: "decide", customerId, decision: "approved", reviewed: true,
    proposalId: proposal.id, proposalVersion: proposal.version, version: a.version };
  assert.equal((await send(approve)).status, 401);
  assert.equal((await send(approve, b.cookie)).status, 409);
  for (const stale of [{ reviewed: false }, { proposalVersion: 0 }, { customerId: "contoso-retail" }]) {
    assert.equal((await send({ ...approve, ...stale }, a.cookie)).status, 409);
  }
  const race = await Promise.all([send(approve, a.cookie), send(approve, a.cookie)]);
  assert.deepEqual(race.map(r => r.status).sort(), [200, 409]);
  const saved = await send(open, a.cookie);
  assert.equal(saved.state.scenarios[customerId].status, "verified");
  assert.equal(saved.state.scenarios[customerId].activeRelease, proposal.targetRelease);
  assert.deepEqual((await send(open, b.cookie)).state, b.state);
  const reset = await send({ type: "reset", customerId, version: saved.version }, a.cookie);
  assert.equal(reset.state.scenarios[customerId].activeRelease, start.activeRelease);
  assert.equal((await send(approve, a.cookie)).status, 409);
  const rejected = await send({ ...approve, version: reset.version, decision: "rejected" }, a.cookie);
  assert.equal(rejected.state.scenarios[customerId].status, "rejected");
  assert.equal(rejected.state.scenarios[customerId].activeRelease, start.activeRelease);
});
