const assert = require("node:assert/strict");
const test = require("node:test");
const previousRun = require("./reuse-ci.cjs");

const tree = "a".repeat(40);
const repo = { id: 42 };
const push = {
  eventName: "push", ref: "refs/heads/main", sha: "merge",
  repo: { owner: "example", repo: "project" }, payload: { repository: repo },
};

function candidate() {
  const pr = {
    number: 17, merged_at: "2026-01-01T00:00:00Z", merge_commit_sha: "merge",
    base: { ref: "main" }, head: { repo, sha: "head" },
  };
  const run = {
    id: 123, conclusion: "success", event: "pull_request", head_repository: repo,
    head_sha: "head", updated_at: new Date().toISOString(),
  };
  const proof = `Verify macOS for refs/pull/17/merge tree ${tree}`;
  const job = (name, ...steps) => ({
    name, conclusion: "success", steps: steps.map(name => ({ name, conclusion: "success" })),
  });
  const jobs = [
    job("changes"), job("lint-and-packaging"),
    job("test-linux", "Run pytest on Linux"),
    job("test-windows", "Run pytest suite on Windows", "Build wheel"),
    job("macos-suite", "Run full pytest suite on Python 3.10", "Run full pytest suite on Python 3.13"),
    job("test-macos (3.10)", proof), job("test-macos (3.13)", proof),
  ];
  const github = { rest: {
    repos: { listPullRequestsAssociatedWithCommit: async ({ commit_sha }) => {
      assert.equal(commit_sha, push.sha);
      return { data: [pr] };
    } },
    actions: {
      listWorkflowRuns: async options => {
        assert.equal(options.workflow_id, "ci.yml");
        assert.equal(options.head_sha, "head");
        assert.equal(options.event, "pull_request");
        return { data: { workflow_runs: [run] } };
      },
      listJobsForWorkflowRun: async ({ run_id, filter }) => {
        assert.equal(run_id, 123);
        assert.equal(filter, "latest");
        return { data: { jobs, total_count: jobs.length } };
      },
    },
  } };
  return { github, pr, run, jobs };
}

test("only main pushes can reuse a full pass for the exact merge tree", async () => {
  const { github } = candidate();
  assert.equal(await previousRun(github, push, tree), 123);
  assert.equal(await previousRun(github, push, "b".repeat(40)), null);
  assert.equal(await previousRun(null, { ...push, eventName: "pull_request" }, tree), null);
  assert.equal(await previousRun(null, { ...push, ref: "refs/heads/topic" }, tree), null);
  assert.equal(await previousRun(null, push, ""), null);
});

test("a missing, skipped, cancelled or failed job never counts as a full pass", async () => {
  for (const job of candidate().jobs) {
    for (const conclusion of ["skipped", "cancelled", "failure", null]) {
      const { github, jobs } = candidate();
      jobs.find(j => j.name === job.name).conclusion = conclusion;
      assert.equal(await previousRun(github, push, tree), null, job.name);
    }
  }
});

test("successful jobs cannot mask skipped platform tests", async () => {
  const { github, jobs } = candidate();
  const tests = jobs.flatMap(job => job.steps).filter(step => step.name.includes("pytest"));
  assert.equal(tests.length, 4);
  for (const step of tests) {
    step.conclusion = "skipped";
    assert.equal(await previousRun(github, push, tree), null, step.name);
    step.conclusion = "success";
  }
});

for (const [reason, change] of Object.entries({
  "direct push": c => { c.github.rest.repos.listPullRequestsAssociatedWithCommit = async () => ({ data: [] }); },
  "fork PR": c => { c.pr.head.repo = { id: 99 }; },
  "different merge": c => { c.pr.merge_commit_sha = "another"; },
  "different head": c => { c.run.head_sha = "older"; },
  "different origin": c => { c.run.head_repository = { id: 99 }; },
  "unsuccessful run": c => { c.run.conclusion = "failure"; },
  "stale pass": c => { c.run.updated_at = new Date(0).toISOString(); },
  "missing job": c => { c.jobs.pop(); },
  "missing proof": c => { c.jobs.at(-1).steps = []; },
  "different PR": c => { c.pr.number++; },
})) {
  test(`requires fresh suites for ${reason}`, async () => {
    const c = candidate();
    change(c);
    assert.equal(await previousRun(c.github, push, tree), null);
  });
}

test("a local macOS pass for the same tree counts as a full pass", async () => {
  const { github, jobs } = candidate();
  const step = { name: `Await local macOS suites for tree ${tree}`, conclusion: "success" };
  jobs.find(j => j.name === "macos-suite").steps = [step];
  assert.equal(await previousRun(github, push, tree), 123);
  step.conclusion = "skipped";
  assert.equal(await previousRun(github, push, tree), null);
  Object.assign(step, { conclusion: "success", name: `Await local macOS suites for tree ${"b".repeat(40)}` });
  assert.equal(await previousRun(github, push, tree), null);
});
