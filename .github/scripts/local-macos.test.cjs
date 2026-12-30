const assert = require("node:assert/strict");
const test = require("node:test");
const local = require("./local-macos.cjs");

const tree = "a".repeat(40);
const repo = { id: 1460780197 };
const owner = { id: 63286611 };
function context() {
  return { eventName: "pull_request", repo: {}, runId: 42, payload: { repository: repo,
    pull_request: { number: 4, user: owner, base: { ref: "main" }, head: { sha: "head", repo } } } };
}
const status = (state, extra) => ({ context: "ChatVault/offline-macOS", creator: owner, state,
  description: `v2 3.10+3.13 PR4 run42.1 ${tree}`, ...extra });

function run(sequence, ctx = context()) {
  let clock = 0, calls = 0;
  const github = { rest: { repos: { listCommitStatusesForRef: async ({ ref }) => {
    assert.equal(ref, "head");
    const next = sequence[Math.min(calls++, sequence.length - 1)];
    if (next instanceof Error) throw next;
    return { data: next };
  } } } };
  return local.wait(github, ctx, tree, "1", { claimMs: 30, resultMs: 100, intervalMs: 10,
    now: () => clock, sleep: async ms => { clock += ms; } });
}

test("only same-repository owner PRs use local macOS testing", () => {
  assert.equal(local.eligible(context(), tree, "true"), true);
  assert.equal(local.eligible(context(), tree, ""), false);
  assert.equal(local.eligible(context(), "", "true"), false);
  for (const change of [
    c => c.eventName = "push", c => c.payload.repository = { id: 1 },
    c => c.payload.pull_request.head.repo = { id: 99 }, c => c.payload.pull_request.head.repo = null,
    c => c.payload.pull_request.user = { id: 7 }, c => c.payload.pull_request.base.ref = "dev",
  ]) {
    const c = context();
    change(c);
    assert.equal(local.eligible(c, tree, "true"), false);
  }
});

test("waits for a matching owner result", async () => {
  const claimed = Array(5).fill([status("pending")]);
  assert.equal(await run([[], new Error("502"), ...claimed, [status("success")]]), true);
  const outage = Array(5).fill(new Error("502"));
  assert.equal(await run([[status("pending")], ...outage, [status("success")]]), true);
  await assert.rejects(run([[status("failure")]]), /reported failure/);
  await assert.rejects(run([[status("error")]]), /reported error/);
  await assert.rejects(run([[status("pending")]]), /Timed out/);
});

test("ignores foreign, stale and superseded results", async () => {
  for (const statuses of [
    [status("success", { creator: { id: 7 } })],
    [status("success", { context: "other" })],
    [status("success", { description: `v2 3.10+3.13 PR4 run42.2 ${tree}` })],
    [status("success", { description: `v2 3.10+3.13 PR4 run42.1 ${"b".repeat(40)}` })],
    [status("pending", { description: "other" }), status("success")],
  ]) await assert.rejects(run([statuses]), /did not start/);
  const fork = context();
  fork.payload.pull_request.head.repo = { id: 99 };
  await assert.rejects(run([[status("success")]], fork), /only accepted/);
});

test("daily runs accept only a matching owner result for that commit", async () => {
  const sha = "c".repeat(40);
  const ctx = { eventName: "schedule", repo: {}, runId: 42, sha, payload: { repository: repo } };
  const daily = (state, extra) => status(state, { context: "ChatVault/daily-macOS",
    description: `v2 3.11+3.12 daily run42.1 ${sha}`, ...extra });
  const check = (statuses, c = ctx) => {
    let clock = 0;
    const github = { rest: { repos: { listCommitStatusesForRef: async ({ ref }) => {
      assert.equal(ref, sha);
      return { data: statuses };
    } } } };
    return local.waitDaily(github, c, "1", { claimMs: 10, resultMs: 20, intervalMs: 10,
      now: () => clock, sleep: async ms => { clock += ms; } });
  };
  assert.equal(await check([daily("success")]), true);
  await assert.rejects(check([daily("failure")]), /reported failure/);
  await assert.rejects(check([daily("success", { creator: { id: 7 } })]), /did not start/);
  await assert.rejects(check([daily("success", { context: "ChatVault/offline-macOS" })]), /did not start/);
  await assert.rejects(check([daily("success")], { ...ctx, eventName: "pull_request" }), /not accepted/);
});
