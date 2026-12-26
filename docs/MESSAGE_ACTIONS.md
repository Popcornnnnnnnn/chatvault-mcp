# Targeted messages and offline actions

**Use the reader for permitted local history. Use the sandbox to rehearse an action on synthetic data.** Neither path starts the desktop chat client. An actual native quote, attachment or client mutation still needs [separate acceptance](ACCEPTANCE.md#native-acceptance-still-required). Never enter real conversations, credentials or files into a rehearsal.

## Choose an interface

| Server options | Tools | Scope |
| --- | ---: | --- |
| Standard stdio or legacy SSE | 50 or 40 | Existing interface, including explicit adapter configuration |
| `--connection-profile DIR` | 9 | [Scoped reads](COMPANION.md) over stdio or authenticated Streamable HTTP |
| Add `--message-tools` | 11 | Also expose allowed session summaries and message counts |
| Add `--action-sandbox --companion PATH` to a fresh action demo | 16 | The 11 reads and five synthetic tools. Stdio only. No live adapter, real account, outbound queue or HTTP endpoint |

For each profile, first check `wechat_core_health`, resolve the exact conversation with `wechat_core_resolve_session`, and select one registered instance using `wechat_core_resolve_instance`. If multiple instances qualify, give its exact `instance` ID. Verify its `generation` before continuing. Keep one profile per account. A shared conversation label, message body or local row number cannot identify a source.

## Read history

- `wechat_core_sessions(limit, offset, unread_only)` returns permitted preview rows, last activity, last sender and unread counts. The total covers the allowed result set. Session previews come from the session snapshot and may differ from the latest visible message.
- `wechat_core_messages`, `wechat_core_search` and `wechat_core_message_count` accept a session and optional `sender`, `type_`, `since` and `until`. The interval uses inclusive Unix seconds. Sender filtering follows the existing ID and display-name search behavior. Mentions require exact member IDs.
- Use `latest=true` for the most recent slice. Page a stable snapshot with `order="desc"` or `"asc"` and the returned cursor. Offset cursors do not freeze a changing database. Restart the query if the snapshot changes. An unreadable shard cannot establish a unique anchor.
- Use `server_id_str` for exact selection, particularly in JavaScript. Keep it as a string. `wechat_core_context` accepts the decimal string. A duplicate ID within one conversation has no usable anchor.
- Compact summaries preserve identity, including a quoted parent when available. They are display data and cannot establish delivery.

## Start a disposable rehearsal

Run from a macOS checkout with the CLI installed and a Swift toolchain. Use a new directory.

```sh
work="$(mktemp -d)"
profile="$work/alpha"
swift build --package-path companion --scratch-path "$work/build" -c release
helper="$(swift build --package-path companion --scratch-path "$work/build" -c release --show-bin-path)/wechat-companion"
chatvault-mcp companion init-demo --profile "$profile" --name alpha --with-actions
chatvault-mcp companion client-config --profile "$profile" --companion "$helper" --action-sandbox
```

The last command prints an MCP stdio entry. It does not install a service. The action demo grants `write` for its private synthetic workspace. This creates no native capability. A normal demo or registered profile cannot be upgraded by adding a server flag. Create a fresh action demo instead.

Use the printed entry or run the server directly from an MCP client with these arguments.

```sh
chatvault-mcp mcp --connection-profile "$profile" --companion "$helper" --action-sandbox
```

For this demo the target is `{"session":"wxid_alice","instance":"demo-alpha","generation":1}`. Use the actual values returned by discovery for any other fixture.

### Review and apply one action

1. Inspect `wechat_sandbox_state` with a `target` object. The response includes the current synthetic unread count, group members where applicable, and up to 100 recent items, recalls and favorites per category.
2. Submit this object to `wechat_sandbox_preview`.

```json
{
  "intent": {
    "idempotency_key": "demo-reply-1",
    "session": "wxid_alice",
    "instance": "demo-alpha",
    "generation": 1,
    "action": "reply",
    "source_id": "5000",
    "body": "Synthetic review only"
  }
}
```

3. Check the profile tag, conversation, instance, login generation, action, original request text, body length, exact source, members and any file digest. A preview reserves a key and changes no conversation. Its confirmation is a binding to the reviewed intent. It is **not human approval** and cannot authorize a real write.
4. Within five minutes call `wechat_sandbox_simulate` with the unchanged `intent` and the returned `confirmation` as a second top-level field. This is the only tool that applies the modeled effect. Repeating the same request cannot create another result.
5. Inspect `wechat_sandbox_state` again. A simulated reply has a distinct `sim-` ID and the selected `parent_id`. The source snapshot is unchanged. To inspect the operation or reconcile uncertainty, pass this object to `wechat_sandbox_operation_get` or `wechat_sandbox_reconcile`.

```json
{
  "target": {"session":"wxid_alice","instance":"demo-alpha","generation":1},
  "idempotency_key": "demo-reply-1"
}
```

### Available actions

Every intent needs the same four identifying fields and an `action`. Omit unrelated fields. Use a distinct key for a distinct request.

| Action | Additional fields | Check |
| --- | --- | --- |
| `text` | `body` | 1–4,096 characters, nonblank |
| `reply` | `body`, `source_id` | One positive server ID in this conversation or an eligible synthetic item |
| `image`, `video` | `asset`, optional `source_id` | Verify the bytes independently of the quoted parent |
| `file` | `asset` | A bounded local file, no path traversal or links |
| `sticker` | `asset` | Exact saved sticker, no visual or name substitution |
| `mark_read` | None | The previewed conversation head must still match |
| `recall` | `source_id` | Only this fixture owner's outgoing item within a 120-second **test policy** |
| `favorite` | `source_id` | Persist a reference to the exact item. Missing bytes remain explicit |

Use `mentions` on group text or replies, for example `["wxid_bob"]` in `demo_team@chatroom`. Select up to 32 distinct current members by ID. Only composed messages accept `draft_only=true`. A staged draft cannot be a reference or silently become a completed message.

The private `action-sandbox/assets` directory contains `sample.png` and `note.txt`. Saved stickers use the separate `stickers` directory with `example.png`. Select an exact basename using ASCII letters, digits, underscores, dots or hyphens, starting with a letter, digit or underscore. The maximum is 96 characters. Fixture files must be regular, owner-only, single-link and at most 8 MiB. The checks inspect PNG, JPEG and small non-fragmented MP4 containers. A recognized video track does not establish decoder compatibility. The simulator copies selected bytes into its private fixture state. It never fetches remote resources.

## Interpret a receipt

All sandbox results identify themselves with `simulation=true`, `external_dispatch=false`, `native_verified=false` and `delivery=not_applicable`. There is no bridge from these IDs to a genuine server message.

| State | Meaning and recovery |
| --- | --- |
| `previewed` | Inspect the exact intent. Use its confirmation only while valid |
| `applying` | A worker owns the attempt. Inspect again using the original key |
| `staged` | A synthetic draft was read back. It has no delivery implication |
| `simulated` | A separate read of the fixture matched the expected result |
| `rejected` | A known precondition failed or a fixture transaction was rolled back. The key is closed |
| `unknown` | A worker exited, a commit was uncertain or proof did not match. Reconcile the original key. Never replay it or replace it with a new key |
| `unavailable` | Access or state is unavailable. Check permissions and the original operation before drawing any conclusion about prior effects |

If the outcome was uncertain, inspect `receipt.initial_uncertainty`, `last_observation` and `checked_at`. Reconciliation records evidence under read permission and cannot apply a second action.

The receipt database stores digests and identifiers. The separate synthetic database contains fixture text and attachments. Protect both files. Keep the workspace intact during recovery. After stopping the synthetic server, discard only the temporary demo directory that you created. No daily profile or production backup is needed.
