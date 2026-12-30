// Owner PRs run both macOS suites in the owner's disposable local VM.
// The local worker reports progress as a commit status bound to this run attempt and tree.
const REPO_ID = 1460780197;
const OWNER_ID = 63286611;
const CONTEXT = "ChatVault/offline-macOS";
const MINUTE = 60000;

function eligible(context, tree, enabled) {
  const { payload, eventName } = context;
  const pr = payload.pull_request;
  return enabled === "true" && eventName === "pull_request" && /^[a-f0-9]{40}$/.test(tree) &&
    payload.repository?.id === REPO_ID && pr?.base?.ref === "main" &&
    pr.head?.repo?.id === REPO_ID && pr.user?.id === OWNER_ID;
}

function expected(context, tree, attempt) {
  return `v2 3.10+3.13 PR${context.payload.pull_request.number} run${context.runId}.${attempt} ${tree}`;
}

async function wait(github, context, tree, attempt, {
  claimMs = 10 * MINUTE, resultMs = 100 * MINUTE, intervalMs = 20000,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)), now = Date.now,
} = {}) {
  if (!eligible(context, tree, "true")) throw new Error("Local macOS results are only accepted for owner PRs");
  const description = expected(context, tree, attempt);
  const start = now();
  let claimed = false;
  for (;;) {
    let proof;
    try {
      const { data } = await github.rest.repos.listCommitStatusesForRef({
        ...context.repo, ref: context.payload.pull_request.head.sha, per_page: 100,
      });
      // Newest first. Statuses from anyone else are ignored.
      proof = data.find(s => s.context === CONTEXT && s.creator?.id === OWNER_ID);
    } catch (error) {
      console.log(`Could not read commit statuses: ${error.message}`);
    }
    const state = proof?.description === description ? proof.state : null;
    if (state === "success") return true;
    if (state === "failure" || state === "error") throw new Error(`Local macOS suites reported ${state}`);
    claimed ||= state === "pending";
    const waited = now() - start;
    if (!claimed && waited >= claimMs)
      throw new Error("The local macOS worker did not start. Rerun, or unset the LOCAL_MACOS_CI variable and rerun all jobs to use a hosted runner.");
    if (waited >= resultMs) throw new Error("Timed out waiting for local macOS results");
    await sleep(intervalMs);
  }
}

module.exports = { eligible, expected, wait };
