# Local memory graph

Build a reusable relationship and fact index from an **already decrypted** WeChat 4.x snapshot. The graph command reads local files only. It never syncs, calls a model, requests keys, starts a service or checks for software updates.

## Quick start

After a successful sync, run these commands with your usual configuration. The names below are fictional.

```sh
chatvault-mcp graph update
chatvault-mcp graph stats --json
chatvault-mcp graph people --limit 20
chatvault-mcp graph groups
chatvault-mcp graph members "Launch Squad"
chatvault-mcp graph neighbors "Alice"
chatvault-mcp graph interactions "Alice"
chatvault-mcp graph topics "Launch Squad"
chatvault-mcp graph facts "Alice" --at 1700003000
chatvault-mcp graph facts "Alice" --history
chatvault-mcp graph context "Alice"
chatvault-mcp graph context "Alice" --at 1700003000 --json
```

Use `chatvault-mcp -c config.json graph update` or `chatvault-mcp graph update --db-dir PATH` to select another snapshot. Apply the same options to queries. The directory should contain `contact/contact.db` and `message/message_*.db`. Session metadata is used when present. Normal config and environment exclusions apply even with an explicit directory.

Run `graph update` again after sync, a privacy change or a contact edit. Use `graph rebuild` to force a fresh projection from the current source. Neither command changes the source tables. The output includes visible totals, `rebuilt` and the number of messages projected in this run (`processed`). Replayed conversations contribute their entire new visible size. Deleting a whole conversation can lower totals while processing zero new rows.

## Reading results

The CLI emits JSON with schema `wechat.graph.v1`. Use `--json` for single-line output. Lists have an `items` array, sorted deterministically and limited to 50 rows by default (`--limit 1..500`). Use `--offset 50` to read the next page. Supply an exact ID from the lists or a unique display name. Exact IDs take precedence. Unknown targets return no rows, ambiguous names require an ID. All times are Unix seconds.

| View | Meaning |
| --- | --- |
| `stats` | Counts of visible people, groups, stored memberships, nonempty sessions, messages, distinct topics and current facts. |
| `people`, `groups` | Visible directory entries, resolved members and observed participants. Includes the account itself when present. A person can be a service account. A person's message count includes their direct conversation and their own posts elsewhere, counting each row once. |
| `members TARGET` | The stored room roster, or the rooms a person belongs to. Membership comes from the contact database. Speakers can leave, and members can be silent. |
| `neighbors TARGET` | Stored memberships plus observed author–conversation links. The membership flag and number of messages on each link are separate. Self-links are omitted. There is no inference that two group members know each other. |
| `interactions [TARGET]` | Counts and first/last times per session and author. In a DM, incoming messages usually have the peer as both session and author. |
| `topics [TARGET]` | Counts of messages naming projects or SKUs, e.g. `Project Atlas`, `项目：星河`, `SKU-42`. Each topic counts at most once per message. |
| `facts [TARGET]` | Current commitments, decisions and preferences with summary, attributes, validity interval, and source session/server/local IDs. Use `--at TS` for a specific time or `--history` for all versions. Verify these rule-based guesses against the source. |
| `context TARGET` | Read-only context card for one visible contact, grouped into `commitments`, `decisions` and `preferences` under `groups`. TARGET must resolve to a person, not a group. Each fact keeps its summary, attributes, validity interval and source session/actor/server/local IDs. Only facts authored by that contact or recorded in a direct conversation with them are included; facts authored by other group members are omitted. Each group is sorted deterministically (newest validity first, then fact ID) and paginated independently with `--limit`/`--offset`. Use `--at TS` for the same validity semantics as `facts`. No completion status is inferred. |

`graph facts --at TS` and `graph context TARGET --at TS` take a nonnegative integer in Unix seconds. A fact is visible from `valid_from` up to, but excluding, `valid_to`. If a correction takes effect at `1700003000`, a query at that second returns the corrected version. Without `--at`, only current facts are returned. The query uses the current snapshot and privacy settings. You cannot combine `--at` with `--history`; `--history` applies only to `facts`.

The context card is available through the CLI and the opt-in MCP graph target resource (`wechat-core://graph/context/TARGET`), which returns current facts only; use `--at TS` on the CLI for historical validity. The card resolves TARGET with the same exact-ID-first and unique-display-name rules as other views. Unknown or excluded targets return `"target": null` and empty groups; a known contact with no matching facts returns their target object and empty groups. Ambiguous display names require an exact ID. The output keeps the `wechat.graph.v1` schema with `"view": "context"`, is deterministic for the same snapshot/options, and makes no model calls. Exclusions remove target contacts, groups and authors before the card is built, and source references stay limited to visible facts.

For interactions, topics and facts a target matches either the conversation or its author. Counts include all visible message types with a resolved sender, positive timestamp and positive server ID. Unmapped tables, unresolved senders, pending local rows and unresolvable membership IDs are skipped. Only plain text up to 2,048 characters is considered for fact and topic extraction to bound regex work. No OCR, embeddings, imported archives or implicit contradiction resolution are involved.

## Storage and privacy

The private cache lives at `<decrypted_dir>/.memory/graph.sqlite` (mode `0600` on POSIX). Treat the whole directory, including SQLite sidecars, like decrypted chat history. It is **unencrypted** and contains identifiers, names, topic labels, inferred attributes and short evidence excerpts. Build output contains only counts and status. Explicit queries can reveal sensitive data. Exclusions apply to sessions, authors and the existing message sanitization rules. Visible plain text can still mention other people.

- The graph checks the current policy and source file fingerprints (including WALs) before and after operations. A missing or stale graph refuses reads, including statistics. Stop concurrent sync if updates keep reporting a changing snapshot.
- An unchanged snapshot skips message reads. On changes the reader streams visible messages in chronological order across shards and deduplicates each session by server ID. A digest of the previous visible prefix allows append-only extraction. Edits, backfills and deletions replay affected conversations. This still reads history to verify prefixes. Memory use includes a set of seen IDs for one conversation.
- Corrections apply within the same conversation and author. Privacy policy changes trigger a full rebuild. Updates commit atomically. Failure preserves the previous projection, which can only be queried if still current.
- Schema v1 rebuilds an unversioned spike database at the cache path from the source. Unrelated standalone spike files are left alone. Unknown future versions are refused. Keep any hand-ingested facts in a separate store. To discard the cache, close readers, remove just the dedicated `.memory` directory and run `graph update` when needed. Rebuild is not secure erasure.

## Optional MCP resources

Build from the CLI, then start the standard MCP server with `CHATVAULT_MCP_GRAPH=1`. The selected toolset must include `wechat_core_relationships`. To keep all MCP reads on the same snapshot, also set `CHATVAULT_MCP_AUTO_SYNC=0`. The default tool and resource lists are unchanged when graph access is off.

```sh
CHATVAULT_MCP_GRAPH=1 CHATVAULT_MCP_AUTO_SYNC=0 chatvault-mcp mcp --transport stdio --read-only
```

Read `wechat-core://graph/stats`, `wechat-core://graph/people`, `wechat-core://graph/neighbors/Alice` or `wechat-core://graph/context/Alice`. The templates take a view and an optional URL-encoded target. Results are limited to 50 rows and current facts. MCP cannot update or rebuild the graph. Existing untrusted-content handling applies. Only enable this for clients allowed to read the results.
