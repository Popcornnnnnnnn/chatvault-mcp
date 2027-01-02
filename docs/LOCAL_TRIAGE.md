# Local message triage

`chatvault-mcp triage` reads UTF-8 JSONL from a file or stdin and writes one
metadata-only alert per accepted message to stdout. It runs offline, with no
account discovery, model, notification, webhook, or background update check.

## Try it

```sh
chatvault-mcp triage --stats <<'EOF'
{"session":"ops","create_time":1800000000,"server_id":1,"content":"Release ready?"}
{"session":"ops","create_time":1800000000,"server_id":1,"content":"Release ready?"}
{"session":"ops","create_time":1800000001,"server_id":2,"content":"urgent"}
{"session":"social","create_time":1800000002,"content":"thanks"}
EOF
```

With default rules and no exclusions, stdout contains one line (formatted here for readability).

```json
{
  "schema": "chatvault.superagent.alert.v1",
  "alert_id": "28180e07b76c4e95f4d5918b579793eb",
  "session_ref": "cdec2b9432e92ed3d3e5153306ef4012",
  "occurred_at": 1800000000,
  "event_type": "mention_or_implicit_ask",
  "priority": "P2",
  "score": 30,
  "reasons": ["implicit_question"],
  "mode": "normal",
  "route": "digest",
  "notification_sent": false,
  "input_line": 1
}
```

Use `input_line` to find the original locally. `--stats` writes only counts to
stderr at EOF. Here the next three lines count as `duplicate`, `cooldown` and
`filtered`. Without `--state-file`, every invocation starts fresh.

## Batch digest mode

Pass `--batch-digest` to collapse digest-routed alerts over the whole input.
Default output is unchanged when the flag is absent.

```sh
chatvault-mcp triage --batch-digest --stats <<'EOF'
{"session":"ops","create_time":1800000000,"server_id":1,"content":"Ready?"}
{"session":"ops","create_time":1800000060,"server_id":2,"content":"Any news?"}
{"session":"ops","create_time":1800000120,"server_id":3,"content":"Done?"}
EOF
```

Interrupt-routed alerts are still written immediately as ordinary alert lines
with their own `alert_id`, `input_line` and existing fields. Digest-routed
alerts are held in memory and written at EOF, one line per `session_ref`
(the same opaque conversation hash as ordinary alerts), ordered by earliest
event time then reference:

```json
{
  "schema": "chatvault.superagent.alert_digest.v1",
  "session_ref": "cdec2b9432e92ed3d3e5153306ef4012",
  "count": 3,
  "first_occurred_at": 1800000000,
  "last_occurred_at": 1800000120,
  "span_seconds": 120,
  "route": "digest",
  "notification_sent": false
}
```

Digest lines contain only the existing opaque `session_ref`, counts and event
timestamps; no message text, display names, senders or new identifying
metadata is added. Privacy exclusions, deduplication, cooldown, rate limits,
quiet/focus routing and `--stats` dispositions are evaluated per input row
exactly as in default mode. Only accepted alerts are counted.

Batch mode uses an in-memory history and refuses `--state-file`, so a failed or
interrupted output cannot consume persistent budget or state. A batch accepts
at most 10,000 digest-routed alerts and 100 distinct conversations; crossing
either bound stops with a nonzero exit and a fixed, data-free message. Split
larger inputs into separate runs. On an input error, queued summaries are
discarded. Interrupts already written can repeat on retry. Deduplicate them
by `alert_id` downstream.

## Read recorded watch alerts

When `sync --watch --superagent-rules FILE` is enabled, accepted alerts are archived in the private per-account watch triage database. Read the most recent alerts without changing that state or reading message bodies:

```sh
chatvault-mcp triage --rules FILE --list-watch --limit 20
```

The command prints one metadata-only alert JSON object per line, newest first, using the same `chatvault.superagent.alert.v1` fields as input mode. It requires the same root configuration and rules file as the watch, rejects input files and batch/state options, and prints nothing when no watch state exists yet. A missing or unreadable state is a nonzero error with a fixed message; the private state is never created by listing.

## Use an existing trigger archive

```sh
umask 077
chatvault-mcp triage --state-file runtime/triage.sqlite --stats archive.jsonl >> alerts.jsonl
```

Run again against the same append-only file after a watch cycle. You can also
pipe complete lines into the same command without the filename. The existing
watcher's opt-in `archive_file` action produces the accepted `timestamp` and
`preview` fields. Each archive line has only the trigger's redacted preview
(up to 200 characters), so missing text, file XML and mention metadata cannot
be recovered. Trigger matching and cooldown happen upstream. This command
does not enable triggers, change their state or start a watcher.

Keep the source archive private. It can contain names, identifiers and text.
Use one dedicated private state directory per account and policy. Never point
`--state-file` at an archive, the watcher's JSON cursor or an existing chat DB.

## Inputs and policy

Each object needs a nonempty `session` string, positive integer Unix seconds
`create_time` (or `timestamp`) and string `content` (or `preview`). Optional
fields are `server_id`, `local_id`, `shard`, `type`, `source`, `sender`,
`sender_wxid` and `session_display_name`. Supply trusted message metadata.
Content is untrusted. Extra fields such as `priority`, `interrupt`, `action`
and `event_type` have no authority. The event generator uses up to 4,000
characters each of content and source. It considers arrival, questions,
mentions and file attachments. Only the highest priority and score wins,
with specific events preferred on ties. Thread heat requires the separate
[EventStore](SUPERAGENT_SPIKE.md) and is outside this stream.

Use the normal root `--config` for privacy and a separate JSON object for
`--rules`. Both are optional.

```sh
chatvault-mcp --config config.json triage --rules triage.json messages.jsonl
```

`notify` is optional and disabled by default. `enabled: true` delivers local desktop notifications for new alerts recorded by `sync --watch`; `routes` defaults to `["interrupt"]` and accepts `"interrupt"` and/or `"digest"` (no duplicates). `retry_seconds` defaults to 30 (5–3600), `max_attempts` to 3 (1–10). `digest_times` defaults to an empty list; when nonempty, digest-routed alerts are batched until the next scheduled local `HH:MM` slot and sent as one metadata-only summary, with `utc_offset_minutes` (default 0, −840–840) selecting the local offset. Notifications contain only metadata fields (priority, event type, route, opaque session reference and reason codes, or digest counts), never message text, names or sender IDs. See [SuperAgent watch triage](CONFIG.md#superagent-watch-triage).

Example `triage.json` with a 30-second cooldown and quiet hours in UTC+8:

```json
{
  "self_id": "owner",
  "self_names": ["Owner"],
  "min_priority": "P2",
  "cooldown_seconds": 30,
  "max_per_minute": 10,
  "tier0": {
    "muted_sessions": ["social"],
    "urgent_keywords": ["urgent", "blocker", "紧急"],
    "p0_senders": ["on-call"],
    "interrupt_p1": true
  },
  "attention": {
    "quiet_start": "22:00",
    "quiet_end": "08:00",
    "utc_offset_minutes": 480,
    "p0_interrupt_in_quiet": false
  }
}
```

- ChatVault's usual config and environment privacy exclusions run before scoring, including per-group member exclusions (`excluded_group_members`).
  Only identifiers and display names present on the row are available. For
  reliable filtering include canonical session and sender IDs and filter at
  the source with full metadata. Tag exclusions stop the command because
  JSONL cannot verify membership. Self filtering requires `self_id` or `self_names`.
- `tier0` accepts [Tier0Rules](../src/chatvault_mcp/superagent/triage.py)
  options. Use arrays of strings for lists and JSON booleans for flags.
  Default `min_priority` P2 accepts P0–P2, dropping routine P3 chatter.
  P0 requires an explicit rule. A configured `p0_keywords` match lets message
  text escalate. Muting or do-not-disturb suppresses even P0.
- `attention` accepts [AttentionPolicy](../src/chatvault_mcp/superagent/firewall.py)
  options. Quiet hours use message time and a fixed offset (default UTC).
  `interrupt` and `digest` are routing suggestions only. By default, consumers receive
  both immediately. With `--batch-digest`, only interrupts are immediate. There is no scheduler.
- Unknown rule fields, invalid types, duplicate JSONL or rules keys, or malformed
  records stop the command with a nonzero exit. The limits are 64 KiB for
  rules and 1 MiB per line including newline. Blank lines are skipped. Input
  errors identify the line without printing message text. When using `--state-file`,
  earlier successful lines remain committed.

## Replay and delivery

- Identity uses session and a positive server ID, then local ID with shard and
  time, then a fingerprint of sender, type, time and truncated content.
  Identical fallback messages in the same second can merge. A later server ID
  or changed preview can change fallback identity.
- All routes, including P0, share the same limits. The per-session cooldown
  defaults to 60 seconds (0–86,400). The global budget defaults to 10 alerts
  per rolling minute (1–600). Boundaries are exclusive. Only emitted alerts
  consume budget. For late rows, both earlier and later alerts within each
  interval count, which can suppress more rows than a sorted replay.
- These limits use event time, so a long archive can emit many lines quickly.
  Rows at least 24 hours behind the newest accepted timestamp expire. History
  older than or equal to 48 hours is pruned on insert, preserving the longest
  cooldown for late messages. Use a fresh state file for an independent replay.
- SQLite stores only stable alert and session hashes and timestamps. These
  hashes are linkable and guessable. Treat outputs and state as private.
  With `--state-file`, the CLI flushes stdout before committing each alert. A crash between output
  and commit can cause a repeat. Deduplicate by `alert_id` downstream. A pipe
  write cannot confirm that the consumer completed its own work.
