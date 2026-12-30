// Owner PRs and the daily run execute both macOS suites in the owner's disposable local VM.
// The local worker reports progress as a commit status bound to this run attempt and revision.
const REPO_ID = 1460780197;
const OWNER_ID = 63286611;
const CONTEXT = "ChatVault/offline-macOS";
const DAILY_CONTEXT = "ChatVault/daily-macOS";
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

async function wait(github, context, tree, attempt, options) {
  if (!eligible(context, tree, "true")) throw new Error("Local macOS results are only accepted for owner PRs");
  return poll(github, context.repo, context.payload.pull_request.head.sha, CONTEXT,
    expected(context, tree, attempt), options);
}

// Only the schedule or someone with write access can start these runs.
async function waitDaily(github, context, attempt, options) {
  const { eventName, payload, sha, runId } = context;
  if (!["schedule", "workflow_dispatch"].includes(eventName) || payload.repository?.id !== REPO_ID ||
      !/^[a-f0-9]{40}$/.test(sha)) throw new Error("Local daily results are not accepted for this run");
  return poll(github, context.repo, sha, DAILY_CONTEXT, `v2 3.11+3.12 daily run${runId}.${attempt} ${sha}`, options);
}

async function poll(github, repo, ref, statusContext, description, {
  claimMs = 10 * MINUTE, resultMs = 100 * MINUTE, intervalMs = 20000,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)), now = Date.now,
} = {}) {
  const start = now();
  let claimed = false;
  for (;;) {
    let proof;
    try {
      const { data } = await github.rest.repos.listCommitStatusesForRef({ ...repo, ref, per_page: 100 });
      // Newest first. Statuses from anyone else are ignored.
      proof = data.find(s => s.context === statusContext && s.creator?.id === OWNER_ID);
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

module.exports = { eligible, expected, wait, waitDaily };
