// The owner posts a separate commit status after both offline suites pass.
// Only the third attempt of the same PR run can consume it.
module.exports = async function verifiedFallback(github, context, tree, attempt) {
  const { repo, payload, eventName, runId, sha } = context;
  const pr = payload.pull_request;
  if (eventName !== "pull_request" || attempt !== "3" || payload.repository.id !== 1460780197 ||
      !pr || pr.base.ref !== "main" || !/^[a-f0-9]{40}$/.test(tree)) return false;

  const { data: statuses } = await github.rest.repos.listCommitStatusesForRef({
    ...repo, ref: pr.head.sha, per_page: 100,
  });
  const proof = statuses.find(s => s.context === "ChatVault/offline-macOS");
  const expected = `v1 3.10+3.13 PR${pr.number} run${runId} ${pr.base.sha} ${tree}`;
  if (proof?.creator?.id !== 63286611 || proof.state !== "success" || proof.description !== expected)
    return false;

  const { data: live } = await github.rest.pulls.get({ ...repo, pull_number: pr.number });
  const { data: main } = await github.rest.git.getRef({ ...repo, ref: "heads/main" });
  if (main.object.sha !== pr.base.sha || live.state !== "open" || live.draft || live.base.ref !== "main" ||
      live.head.sha !== pr.head.sha || live.base.sha !== pr.base.sha ||
      live.merge_commit_sha !== sha) throw new Error("The tested PR changed");

  const ids = new Set();
  for (const n of [1, 2]) {
    const { data } = await github.rest.actions.listJobsForWorkflowRunAttempt({
      ...repo, run_id: runId, attempt_number: n, per_page: 100,
    });
    const jobs = data.jobs.filter(j => j.name === "macos-suite");
    const [job] = jobs;
    if (data.total_count !== data.jobs.length || jobs.length !== 1 ||
        job.run_id !== runId || job.run_attempt !== n || job.head_sha !== pr.head.sha || ids.has(job.id) ||
        job.status !== "completed" || job.conclusion !== "cancelled" ||
        job.runner_id !== 0 || job.runner_name || job.steps.length ||
        !job.labels.includes("macos-15") ||
        !(Date.parse(job.completed_at) <= Date.parse(proof.created_at)))
      throw new Error("Expected two unassigned macOS jobs");
    ids.add(job.id);
    const { data: notes } = await github.rest.checks.listAnnotations({
      ...repo, check_run_id: job.id, per_page: 100,
    });
    if (!notes.some(note => note.annotation_level === "failure" &&
        note.message.trim() === "The job was not acquired by Runner of type hosted even after multiple attempts"))
      throw new Error("Missing hosted runner allocation failure");
  }
  return true;
};
