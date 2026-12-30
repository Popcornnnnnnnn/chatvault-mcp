// Only a successful GitHub run for this merge can replace the post-merge suites.
// The two existing macOS checks record the tested Git tree in their step names.
module.exports = async function previousRun(github, context, tree) {
  if (context.eventName !== "push" || context.ref !== "refs/heads/main" ||
      !/^[0-9a-f]{40}$/.test(tree)) return null;

  const { repo, sha } = context;
  const { data: pulls } = await github.rest.repos.listPullRequestsAssociatedWithCommit({
    ...repo, commit_sha: sha,
  });
  const [pr] = pulls;
  if (pulls.length !== 1 || !pr.merged_at || pr.merge_commit_sha !== sha ||
      pr.base.ref !== "main" || !pr.head.repo || pr.head.repo.id !== context.payload.repository.id) {
    return null;
  }

  const { data: runs } = await github.rest.actions.listWorkflowRuns({
    ...repo, workflow_id: "ci.yml", event: "pull_request", head_sha: pr.head.sha, per_page: 1,
  });
  const [run] = runs.workflow_runs;
  if (run?.conclusion !== "success" || run.head_repository?.id !== pr.head.repo.id ||
      run.head_sha !== pr.head.sha || run.event !== "pull_request" ||
      !(Date.parse(run.updated_at) > Date.now() - 7 * 86400000)) return null;

  const { data } = await github.rest.actions.listJobsForWorkflowRun({
    ...repo, run_id: run.id, filter: "latest",
  });
  const proof = `Verify macOS for refs/pull/${pr.number}/merge tree ${tree}`;
  const required = Object.entries({
    changes: [],
    "lint-and-packaging": [],
    "test-linux": ["Run pytest on Linux"],
    "test-windows": ["Run pytest suite on Windows"],
    "macos-suite": ["Run full pytest suite on Python 3.10", "Run full pytest suite on Python 3.13"],
    "test-macos (3.10)": [proof],
    "test-macos (3.13)": [proof],
  });
  if (data.total_count !== required.length || data.jobs.length !== required.length) return null;
  const passed = (job, expected) =>
    job.steps?.some(step => step.name === expected && step.conclusion === "success");
  const verified = required.every(([name, steps]) => {
    const job = data.jobs.find(j => j.name === name);
    if (job?.conclusion !== "success") return false;
    if (name === "macos-suite" && passed(job, `Await local macOS suites for tree ${tree}`)) return true;
    return steps.every(expected => passed(job, expected));
  });
  return verified ? run.id : null;
};
