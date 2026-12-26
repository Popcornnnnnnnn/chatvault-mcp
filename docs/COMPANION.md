# Read-only connection profiles

Use one private directory and one MCP process per account. Each profile has its own policy, registration, optional snapshot and HTTP token. The Swift Companion reads **explicit local registrations**. A publisher supplies the observations. The Companion never enumerates running applications, accesses a client session or asks for login credentials. An instance marked `ready` has usable metadata under the current policy. Desktop support still requires an independent test.

Use the existing `chatvault-mcp mcp` command without profile options to keep the standard 50 tools or 40 core tools. The connection profile exposes [nine read-only tools](TOOLS.md#connection-profile) by default. Add `--message-tools` for session summaries and counts. The default profile catalog has no send, sync, import, export, queue-control or permission-changing tool. Only a new synthetic demo with explicit flags can expose the [action rehearsal](MESSAGE_ACTIONS.md). See [multiple accounts and client launches](ROADMAP.md#multiple-accounts-and-client-launches) for the launch boundary.

## Try it without a Desktop Chat 4.x account

From a checkout with the Python package installed and Swift 5.9 or newer on macOS, build the standalone helper in a scratch directory. These examples use synthetic data. They do not install a service or change any client configuration.

```sh
work="$(mktemp -d)"
profile="$work/alpha"
swift build --package-path companion --scratch-path "$work/build" -c release
helper="$(swift build --package-path companion --scratch-path "$work/build" -c release --show-bin-path)/wechat-companion"
chatvault-mcp companion init-demo --profile "$profile" --name alpha
chatvault-mcp companion status --profile "$profile" --companion "$helper"
chatvault-mcp companion client-config --profile "$profile" --companion "$helper"
```

Check for `source=synthetic`, `protocol=1`, `state=ready`, `snapshot=available` and `native_send=false`. The final command prints a stdio client entry. It uses the current Python interpreter and absolute paths. Keep the directory and executable available as long as the client uses the entry. The entry contains private paths and no token. Copying the JSON is optional.

The [independent desktop window](DESKTOP.md) accepts one to eight initialized profiles. Add `--with-desktop` to a new demo to include social fixtures, a silent test clip and a private desktop database. A registered copy needs explicit initialization. The optional `--desktop-tools` flag exposes eight scoped reads on stdio. All owner actions stay outside that registry.

For [contacts, groups, Moments and notes](SOCIAL.md), enable `--social-tools` on a registered copy or include `--with-social` when creating a new demo. The same demo can opt into `--social-sandbox` for synthetic changes with a separate ledger. It cannot reach the outbound queue. Use `companion social pick` to select exact IDs and `companion social save` for an owner-only Moments ZIP.

For [private media jobs](MEDIA_JOBS.md), create a new demo with `--with-media` and use `--media-tools` on the stdio server or client-config command. The helper remains read-only. Python stores job output separately in the selected profile. Automatic acquisition limits start disabled.

Run the server directly with `chatvault-mcp mcp --connection-profile "$profile" --companion "$helper"`. Omit `--companion` to exercise local snapshot reads with discovery turned off. The one-time demo observation goes stale after an hour. Create a new profile to repeat the experiment. Stop the processes before removing their temporary directory.

## Local startup check

A trusted helper answers `--build-info` without attaching a profile. The [maintenance command](MAINTENANCE.md#check-this-installation) checks the installed package and selected binaries. Add a desktop profile to check its exact owner binding, negotiated protocol and read and event grants. A different ready registration cannot satisfy that check. Existing read-only discovery still works without the desktop workspace.

## Native window check

To check a Mac desktop without opening the desktop chat client, use an owner-controlled build of [`wechat-desk`](DESKTOP.md#try-the-demo). Supply the absolute path of the project executable. No profile or existing server is required.

```sh
chatvault-mcp companion window-status --app "$desk"
```

Add `--stdio` to start an isolated MCP server with exactly one zero-argument [observation tool](TOOLS.md#native-window-status). It cannot start the client, select a login, access conversations, register a profile or send. No login or Accessibility prompt appears. If the desktop program is replaced, restart the observer with the newly verified program.

The command checks the Tencent Developer ID build at `/Applications/WeChat.app` and matching running code in the current macOS session. It samples twice at least 1.25 seconds apart. This catches short-lived second instances when they change between the two samples. It does not monitor continuously. It reads only top-level window types when Accessibility is already available. The report contains no process IDs, window titles, account names or message data.

| Observation | Interpretation |
| --- | --- |
| `observed` with `instances` | Number of matching running applications at both samples. One application may own several windows. |
| `windows.standard` and `windows.dialogs` | Separate window classes. A standard window could also be an independent chat or a login screen. |
| `windows.instances_with_standard_windows` | Number of observed processes with at least one standard window. This does not count authenticated accounts. |
| `window_access=permission_required` or `unavailable` | Window totals are omitted. No permission changes are attempted. |
| `state=unavailable` | The installation, app identity or samples could not be verified. Check `code`. Never use a previously returned count as a fallback. |

`verified_accounts` is always null. The observer provides no evidence of message delivery. A supported, independent account binding and separate read authorization are required before any registration or message access.

## Session totals for one account

Use this independent, owner-only reader to check an existing local sync output without exposing the session list. Start one process per account. A count requires an authorized session snapshot for that source.

For a new account without a snapshot, choose a **new** reader directory under an existing owner-only parent outside the account's own storage. Run the following once and provide the independently verified absolute path ending in `db_storage` at the hidden prompt. The command also accepts one path on standard input. It takes no password, keys or message data.

```sh
chatvault-mcp companion init-session-source --directory "$reader"
account_config="$reader/source.json"
```

This creates a private config and an empty `decrypted/session` directory. The config contains private paths. Only the local owner should access it. It pins the source file and output directory identities across reader restarts and assigns separate locations for storage, exports and runtime files. It never creates credentials, starts synchronization, changes another config or installs an MCP entry. If the source or output is replaced, verify ownership again and prepare a new directory.

For an existing sync output, use its private config file (mode `0600`) with absolute `db_dir` and `decrypted_dir` values. The first path ends in the account's `db_storage`. The second points to its own sync output. If the config includes `wxid`, it must match the source account directory name exactly.

```sh
chatvault-mcp companion session-counts --config "$account_config"
chatvault-mcp companion session-counts --config "$account_config" --stdio
```

The stdio process exposes only [`wechat_session_counts`](TOOLS.md#session-counts). It has no arguments. The reader checks the selected config, source file identity, sync record, output directory, file permissions and outstanding journal changes before and after the query. It takes a shared lock on the sync writer's existing lock file. It uses SQLite 3.37 or later on POSIX, with read-only, immutable access to the published session table. It inspects the native source by file metadata only. It never initiates sync or selects the most recently active account.

Only use this account-wide observation when authorized to count the entire table. It is independent of the conversation allowlist in a connection profile. Active privacy exclusions, ambiguous environment overrides, a missing receipt, an unmatched source and an uncommitted output all prevent a count. A changed config or replaced source requires a new process after verification. Wait for the authorized publisher to finish if the snapshot is stale or busy. Never reuse a different account's snapshot.

This check relies on a trusted local sync writer and its `session.db.syncstate.json`. The record describes the source file. It does not authenticate a live login or cryptographically attest to the output. Independently confirm which login owns the source before attributing counts.

## One-time visible list observation

An owner who has separately authorized and verified a local observation can share its aggregate for up to 30 seconds. This is a separate source from session totals. It cannot establish a login, account-wide unread count, message identity or delivery. The MCP process has no capture or refresh command.

The owner starts `chatvault-mcp companion visible-sessions --config "$account_config" --sample-fd "$fd" --stdio` with the read end of a prefilled POSIX pipe inherited at a descriptor above 2. Close the write end before starting the reader. Omit `--stdio` to check the result locally. Do not put sample data or private identifiers in command arguments.

Supply exactly one UTF-8 JSON object of at most 1,024 bytes. All fields are required. Extra fields, text, booleans in numeric fields, future dates, expired observations and mismatched bindings are rejected.

| Field | Contract |
| --- | --- |
| `version` | Integer 1 |
| `session_binding` | The four integer device and inode values of the source file and output directory in the pinned configuration. Verify the window's ownership independently before supplying them |
| `observed_at` | Unix seconds when the observation was taken |
| `visible_rows` | Complete rows recognized in the visible list, between 0 and 512 |
| `red_badges` | Rows with a red marker, at most one per visible row |

The publisher is trusted to report the correct observation. File identities constrain routing and do not prove the counts. The reader rechecks the binding on each call. Use a new authorized observation for any further measurement. The package includes no desktop sampler for this interface.

## Streamable HTTP

The same profile can serve authenticated MCP at `http://127.0.0.1:8302/mcp`. Use one free port per process. The REST API and legacy SSE endpoint remain separate.

```sh
chatvault-mcp companion client-config --profile "$profile" --transport streamable-http --port 8302
chatvault-mcp mcp --connection-profile "$profile" --companion "$helper" --transport streamable-http --port 8302
```

- Supply the contents of the private `http-token` file as a Bearer credential through your client's secret store. The printed HTTP configuration uses a `${CHATVAULT_MCP_HTTP_TOKEN}` placeholder. Use a client that supports substitution or configure a protected header directly. The server reads the file for each request. Never put the value in an argument, URL, repository or log.
- `chatvault-mcp companion rotate-token --profile "$profile"` replaces that file atomically. On detecting rotation the server drains active requests, closes notification streams and retires idle sessions before accepting the new credential. Reconnect and initialize a new session. An existing session ID cannot be transferred.
- One token represents one trusted owner. Clients sharing that token have the same access and can terminate each other's sessions if they know the session ID. Use separate profiles and credentials for independent trust boundaries. Treat the session ID as private.
- Bind to `127.0.0.1` or `::1` only. `localhost` selects `127.0.0.1`. The Host must match the bound authority including port. A supplied Origin must be the matching HTTP origin. Pass the same `--host` and `--port` to the server and `companion client-config`. No proxy headers are trusted.
- The endpoint uses the Python MCP SDK's stateful transport. It accepts up to 32 sessions, a 1 MiB request and a five-minute idle period. Reinitialize on a missing or expired session. Use event cursors for application-level recovery.
- For a standalone sandbox without a connection profile, use `mcp --demo --demo-dir DIR --transport streamable-http --http-token-file FILE` with an independently generated owner-only token. The HTTP demo limits the standard catalog to local reads. Profile mode uses its own credential and refuses a token override.

## Selecting a conversation

Use `wechat_core_resolve_session` to look up an allowed conversation by name, remark, alias or exact identifier. The reader filters permissions before ranking candidates and checks ambiguity before truncating the page. If `ambiguous=true`, inspect the candidates and select a stable identifier. Then use that identifier for local reads or for `wechat_core_resolve_instance`. Only an event handle can be used with an event request.

## Access and recovery

Only local owner commands can change a profile. Each policy update creates a new revision and stores up to 32 change summaries within that private profile. Summaries include time, revision, switches and counts. They contain no message bodies or conversation identifiers. Read the current settings with `chatvault-mcp companion policy --profile "$profile"`.

```sh
chatvault-mcp companion policy --profile "$profile" --grants read,events --conversation wxid_alice
chatvault-mcp companion policy --profile "$profile" --disabled
chatvault-mcp companion policy --profile "$profile" --enabled --grants read
```

The conversation options replace the allowlist. Repeat the option for more than one conversation. Grants are also replaced as a set. An empty grant string revokes every grant. Use `--instance ID` to pin one registration or `--instance ''` to return to unique-match routing.

| Condition | Effect and recovery |
| --- | --- |
| Disabled account, read permission removed or unreadable policy | No profile data, notification or queue dispatch. Check the selected owner's policy |
| `not_configured`, `disconnected`, `timeout` | Discovery is unavailable. Authorized snapshot queries still work. A later observation may reconnect |
| `unsupported_protocol`, `unsupported_build` | Keep native actions unavailable. Check the publisher contract and the exact expected build |
| `logged_out`, `stale_login`, `stale_registration`, `stale_events` | Obtain a fresh observation from the correct login. A new login needs a higher generation. If an event sequence went backwards, restore its continuity or establish a new generation and resynchronize |
| `ambiguous_instance` | Resolve an exact instance explicitly or pin it locally. No selection by display name, list position or recency |
| `stale_handle` | Resolve again after verifying scope. An old handle cannot follow another instance |
| `snapshot_mismatch` or `snapshot_changed` | Stop using the snapshot. Verify its binding, location and provenance before restarting the reader |
| `gap` | Retain the last processed cursor. Inspect the reason and resynchronize the affected conversation. Resume explicitly only after accepting the coverage gap |

`read` is required for any data. `media` adds local availability inspection. `events` adds content-free notifications and cursor reads. `write` can only restrict an independently configured [reply adapter](REPLY.md#profile-gated-replies). The scoped MCP and Swift helper have no write instruction.

Keep the last processed event cursor independently of the subscription. A temporary disconnect, expired observation or ambiguity suppresses hints. Recovery within the same scope prompts a fresh read, even when its head is unchanged. Logout, a new login or revoked access ends the old subscription. Resolve the intended instance and subscribe again after verifying permissions. A silent stream alone cannot establish that there were no changes.

## Local registration contract

An independent, authorized publisher can use `chatvault-mcp companion init --profile DIR --build BUILD` with a new directory. The prompt expects the exact configured account ID. Never enter a password, key or code. Only the SHA-256 digest of the trimmed UTF-8 identifier is retained for matching. This digest is private and conveys no authority. The new profile starts disabled with no permissions. Enable only the intended conversations and grants after verifying the source.

Publish a full inventory through `chatvault-mcp companion register --profile DIR < observation.json`. This operation updates private registration metadata only. The publisher must observe the instance state independently and renew it within 60 seconds for a registered profile. It must retain a monotonic login generation per instance across restarts. The account digest in every record must match. The example uses placeholders for the digest and timestamp.

```json
{
  "version": 1,
  "instances": [{
    "account": "<64 lowercase hex digits>",
    "id": "test-desktop",
    "build": "demo-v1",
    "generation": 1,
    "observed_at": 1700000000,
    "connected": true,
    "logged_in": true,
    "enabled": true,
    "grants": ["read", "events"],
    "conversations": [{
      "id": "wxid_alice",
      "head": 2,
      "events": [{"seq": 1, "kind": "snapshot_changed"}, {"seq": 2, "kind": "messages_changed"}]
    }]
  }]
}
```

- Use Unix seconds for `observed_at`. The accepted future clock skew is five seconds. The expected build is a publisher label. It cannot serve as evidence of any Desktop Chat 4.x version.
- A document may contain at most 32 instances, 128 conversations per instance and 256 retained events per conversation within 256 KiB. Use distinct instance IDs and distinct conversation IDs in each instance. The event array is a contiguous suffix ending at `head`. The three change kinds are `messages_changed`, `media_changed` and `snapshot_changed`. Message payloads are outside this protocol.
- The profile owner and publisher are trusted to label observations truthfully. The protocol checks shape, scope, freshness and continuity. No component independently authenticates a live desktop login.
- An optional private snapshot belongs at `DIR/snapshot/decrypted` in the existing reader format. Its publisher must supply `binding.json` inside that directory containing only `{"account":"<matching digest>"}`. Local media for registered snapshots belongs beneath `DIR/snapshot/media`. Use owner-only directories and regular files. No component automatically imports a daily profile, fetches missing bytes or starts synchronization.
- Keep profile directories at mode `0700` and control files at `0600`. Select the trusted helper explicitly by absolute path. A user-writable registration cannot supply an executable or command. The owner is responsible for the provenance of both the executable and the snapshot.
