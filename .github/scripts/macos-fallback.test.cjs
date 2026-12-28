const assert = require("node:assert/strict");
const test = require("node:test");
const verify = require("./macos-fallback.cjs");

const tree = "a".repeat(40);
const head = "b".repeat(40);
const base = "c".repeat(40);
function fixture() {
  const pr = { number: 4, base: { ref: "main", sha: base }, head: { sha: head } };
  const context = { eventName: "pull_request", repo: {}, runId: 42, sha: "merge",
    payload: { repository: { id: 1460780197 }, pull_request: pr } };
  const live = { ...pr, state: "open", draft: false, merge_commit_sha: "merge" };
  const proof = { creator: { id: 63286611 }, state: "success", context: "ChatVault/offline-macOS",
    description: `v1 3.10+3.13 PR4 run42 ${base} ${tree}`, created_at: "2026-01-02T00:00:00Z" };
  const jobs = [1, 2].map(n => ({ name: "macos-suite", id: n, run_id: 42, run_attempt: n, head_sha: head,
    status: "completed", conclusion: "cancelled", runner_id: 0, runner_name: "", steps: [],
    labels: ["macos-15"], completed_at: "2026-01-01T00:00:00Z" }));
  const note = { annotation_level: "failure",
    message: "The job was not acquired by Runner of type hosted even after multiple attempts" };
  const main = { object: { sha: base } };
  const api = { rest: {
    git: { getRef: async () => ({ data: main }) },
    repos: { listCommitStatusesForRef: async ({ref}) => {
      assert.equal(ref, head);
      return { data: [proof] };
    } },
    pulls: { get: async () => ({ data: live }) },
    actions: { listJobsForWorkflowRunAttempt: async ({run_id, attempt_number}) => {
      assert.equal(run_id, 42);
      return { data: { total_count: 1, jobs: [jobs[attempt_number - 1]] } };
    } },
    checks: { listAnnotations: async () => ({ data: [note] }) },
  } };
  return { api, context, proof, live, jobs, note, main };
}

test("only a matching owner attestation after two capacity failures can replace a hosted run", async () => {
  const { api, context } = fixture();
  assert.equal(await verify(api, context, tree, "3"), true);
  for (const attempt of ["1", "2", "4"]) assert.equal(await verify(null, context, tree, attempt), false);
  assert.equal(await verify(api, context, "d".repeat(40), "3"), false);
  for (const change of [
    c => c.context.eventName = "push", c => c.context.payload.repository.id++,
    c => c.context.runId++, c => c.context.payload.pull_request.number++,
    c => c.proof.creator.id++, c => c.proof.state = "failure", c => c.proof.context = "other",
  ]) {
    const c = fixture();
    change(c);
    assert.equal(await verify(c.api, c.context, tree, "3"), false);
  }
});

test("reject stale evidence, real failures, cancellations and duplicate attempts", async () => {
  for (const change of [
    c => c.main.object.sha = "new", c => c.jobs[0].run_id++,
    c => c.live.base = { ref: "main", sha: "new" }, c => c.live.head = { sha: "new" },
    c => c.live.merge_commit_sha = "different", c => c.live.draft = true,
    c => c.proof.created_at = "2025-01-01T00:00:00Z", c => c.jobs[1].id = 1,
    c => c.jobs[0].runner_id = 10, c => c.jobs[1].steps.push({ conclusion: "failure" }),
    c => c.jobs[0].conclusion = "failure", c => c.jobs[1].head_sha = "other",
    c => c.note.message = "Manually cancelled",
  ]) {
    const c = fixture();
    change(c);
    await assert.rejects(verify(c.api, c.context, tree, "3"));
  }
});
