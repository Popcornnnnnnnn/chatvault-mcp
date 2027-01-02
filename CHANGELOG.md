# Changelog

All notable changes to `ChatVault MCP` (`chatvault-mcp`, formerly `wechat-mcp`) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- [Encrypted snapshot HTTP transport](docs/E2E_SYNC.md) (#193). `e2e-sync --relay-url URL` exchanges one opaque encrypted snapshot with an HTTP(S) relay using `If-None-Match`/`If-Match` conditional writes. Optional `CHATVAULT_E2E_RELAY_TOKEN` sends bearer authentication. Redirects are not followed, only 200/201/204 count as successful writes, and local directory relays remain the default.
- [SuperAgent watch notifications](docs/LOCAL_TRIAGE.md#read-recorded-watch-alerts) (#188, #190, #192). `sync --watch --superagent-rules FILE` can deliver metadata-only local notifications with durable retries and optional `digest_times`/`utc_offset_minutes` scheduled summaries. `triage --rules FILE --list-watch` lists archived alerts read-only. Message text, names and sender IDs stay out of notifications.
- [Memory graph context resource](docs/MEMORY_GRAPH.md) (#187). When memory graph resources are enabled, `wechat-core://graph/context/TARGET` returns the current facts and evidence for one target. Historical views remain available through the CLI with `--at`.
- [Moments actions and example macOS UI helper](docs/SOCIAL.md#dispatch-through-a-local-moments-helper) (#178, #179, #182, #185, #186). An approved social preview can dispatch a like, unlike, comment, reply or publish through an opt-in local command adapter. The example helper in `scripts/wechat_ui_helper.swift` supports `publish`, `like`, `unlike`, `comment` and `reply`; external dispatches may change real Moments, and native verification is reported separately.
- [Outbound voice call sandbox](docs/TOOLS.md#outbound-voice-call-sandbox) (#180, #183, #185). `call-control` previews a contact, account and optional timed hang-up, then CLI approval can dispatch through a trusted local helper or simulate offline. A separate stdio sandbox exposes preview and status tools.
- [Group member exclusions](docs/CONFIG.md) (#191). `excluded_group_members` maps a group ID or name to member IDs or names hidden only inside that group. CLI, MCP, REST, exports and reports apply the same fail-closed filter; offline JSONL triage filters only identities present in each record.
- [Daily group digest](docs/TOOLS.md#daily-group-digest) (#181). Use `group-digest` to read one local calendar day for selected group IDs as JSON. The result includes the latest sync status and flags intervals with uncertain coverage.
- [Local source authorization](docs/CONFIG.md#local-source-authorization) (#170). Use `setup --onboard` to authorize one local account or forwarded ZIP, or try an isolated demo. `setup --interactive` guides client configuration and `setup --verify` checks local query readiness. `setup --revoke` blocks subsequent access through the saved grant, including on running MCP and REST services, while retaining local files.
- [Portable offline archives](docs/MEDIA_JOBS.md#portable-offline-archive) (#169). On POSIX, `archive export` saves one session with an HTML transcript, manifest and local attachments. `archive verify` checks the copy offline. Attachment states are `original`, `preview_only`, `missing` and `unknown`. Archives are unencrypted and copied attachments are unredacted. No recovery or write-back occurs.

### Changed
- **Staged send limits and bridge echo checks (#176).** `send_outbound_mode` can restrict CLI, MCP and Python sends to drafts. A configured loopback bridge must report compatible capabilities before writes, and conflicting body or text echoes are quarantined instead of accepted as receipts.
- [Group join](docs/GROUP_JOIN.md#configuration) (#156) now previews requests by default. When `auto_join_group.auto_submit` is omitted, the adapter receives `false`. Set it to `true` explicitly to keep automatic submission. Explicit values are unchanged.
- Service-account messages (`biz_message_*.db`), including template cards and article pushes, are included by default in core sync, history, search, statistics, unread previews and timelines. Set `CHATVAULT_INCLUDE_BIZ_MESSAGES=0` (or `false`/`off`) in both the sync and reader processes to exclude them; `1`/`true`/`on` enables them explicitly. Relationship analysis and the persistent personal chat index continue to omit service pushes.

### Fixed
- Shadow bootstrap now reports when a running desktop client prevents the shadow copy from staying open, distinguishing that case from a generic early exit (#167, #168).
- Portable archive verification rejects manifests whose attachment status conflicts with copied files or recorded evidence (#174). Export and verification require POSIX owner-only permissions; Windows remains unsupported.
- Voice screening rejects non-boolean switches before routing audio (#177).
- Service-account `mmreader` cards now parse article entries and mini-program metadata before falling back to template cards, even when `template_header`/`template_detail` are present. Combined article cards keep `article_list`/`articles`. Mini-program cards keep available metadata, including `app_name`.
- **Mini-program cards:** Type-49 cards with common subtypes 33, 36, 40 and 44 now expose sanitized `title`, `description`, `app_name`, `appid`, `username` and `pagepath` metadata with query strings and fragments removed, stay searchable in compact and timeline queries, honor hide-list source checks, and render safe details in Obsidian and HTML exports. Mini-program detection takes precedence over embedded `mmreader` template headers/details, including empty templates. Reading cards never launches or opens a mini program.

## [0.13.0] - 2026-12-30

### Added
- [Call handoff](docs/TOOLS.md) (#60). Use `calls --transcripts --open ID --handoff` to review a saved call without opening the viewer.
- [Batch triage](docs/LOCAL_TRIAGE.md#batch-digest-mode) (#61). `triage --batch-digest` groups routine alerts by conversation at the end of the input and emits interruptions immediately.
- [OCR reconciliation](docs/VISION_FALLBACK.md#offline-reconciliation) (#62). Compare saved poll output with existing messages using `vision --poll-session SESSION --reconcile POLLS EXISTING` without importing data.
- [Contact context](docs/MEMORY_GRAPH.md) (#63). `graph context TARGET` shows facts with supporting evidence. Use `--at` to review an earlier point in time.
- [Snapshot preview](docs/E2E_SYNC.md) (#64). `e2e-sync diff SOURCE` reports what a push would change without writing to the relay or local checkpoint.
- [Order review](docs/WORKFLOW.md#review-pending-changes) (#65). `workflow review` shows pending changes, reversals, stale revisions and conflicting proposals without approving or exporting them.
- [Desktop demo guide](docs/DESKTOP.md) (#66). A dismissible English and Chinese walkthrough introduces sample messages and read-only rule previews in synthetic workspaces.
- [Windows reference adapter](docs/GROUP_JOIN.md#bundled-windows-reference-adapter) (#156). The source distribution includes an experimental desktop adapter and the adapter request supports a local `image_path`. Set `auto_submit` to `false` for preview. Preview still sends an image to File Transfer. The live group application form remains unverified.

### Changed
- On Windows, `sync --watch` uses directory notifications to detect database changes and falls back to polling when needed.

### Fixed
- The opt-in group QR scanner waits up to 60 seconds for delayed local images. Restarts and duplicate records preserve the original deadline.
- Windows previews stop when the chat or input field is ambiguous, focus changes, or a draft already exists.

## [0.12.0] - 2026-12-29

### Added
- [Self-contained macOS desktop demo](desktop/README.md) (#66). Build a local app and repeat its offline first-launch check with two disposable synthetic workspaces and 32 bilingual SwiftUI views.
- **Live call takeover** ([docs/TOOLS.md](docs/TOOLS.md#call-assistant-on-macos)) (#60). **Take over call** in the GPT-Live live view stops audio upload and playback, cancels steering and the active response, and restores the microphone and speakers immediately, even before hang-up. It works without the agent file or steering permission, is idempotent, records a local `takeover` event in saved transcripts and reports `manual_takeover` with `taken_over: true` in `--json`.
- [Offline incremental sync demo](docs/E2E_SYNC.md#offline-incremental-demo) (#64). `e2e-sync demo` verifies two-device convergence, receipt priority, restart and replay, and device revocation using temporary synthetic data.
- [Offline reconciliation preview](docs/VISION_FALLBACK.md#offline-reconciliation) (#62). `vision --reconcile PERCEIVED EXISTING` compares two JSONL files and reports matches, new observations, duplicates and possible conflicts without importing messages.
- [Opt-in SuperAgent watch triage](docs/CONFIG.md#superagent-watch-triage) (#61). `sync --watch --superagent-rules FILE` routes newly appended messages through local triage and saves metadata-only alerts with per-account, per-database restart positions. Late messages remain eligible.
- [Workflow compensation](docs/WORKFLOW.md#reverse-an-applied-change) (#65). `workflow compensate ID` proposes an inverse CSV or JSONL change for fresh approval. Execution rejects stale revisions and appends a new row while retaining the original receipt and evidence.
- Point-in-time graph facts (#63): `chatvault-mcp graph facts TARGET --at UNIX_SECONDS` queries facts valid in `[valid_from, valid_to)`, mutually exclusive with `--history`.
- Compatibility matrix now separates the pending macOS 27.3.1 + WeChat 4.2.1 (270692) shadow report from verified builds and adds a safe four-field feedback template (#46).

## [0.11.0] - 2026-12-28

### Added
- **Opt-in group join from QR images (#156)**: watch allowlisted source chats for new image messages, recognize group QR codes with the optional `qr` extra or a local decoder command, fill configurable request messages, and delegate official-client joining to a local desktop adapter. Adds `chatvault-mcp group-join check|state`, `auto_join_group` configuration, JSONL events, loopback webhook delivery, `GET /api/group-join/state`, and strict no-resubmit handling for unclear outcomes. Read-only defaults and the MCP tool catalog are unchanged; see [docs/GROUP_JOIN.md](docs/GROUP_JOIN.md).
- **Platform watcher backends (#155)**: extract shared watcher logic, keep the macOS/BSD kqueue backend, and add a native Linux inotify backend for `sync --watch` with inode tracking, directory recreation handling and `poll()`-based waits. Polling remains the fallback on other platforms.

## [0.10.2] - 2026-12-28

Diagnostics and documentation patch. All features and runtime behavior are preserved.

### Changed
- Document the read-path versus explicit key-access split: the default package keeps every feature, normal queries do not touch the client process, and normal CLI import does not load process key extractors. Add a dedicated lazy-import regression test.
- Add safe next-step hints for each shadow-bootstrap diagnostic code and surface zero-intrusion key/ZIP alternatives in extraction failures, doctor hints and the troubleshooting guide.
- Update README, skill and plugin demo pins to PyPI `0.10.2`.

## [0.10.1] - 2026-12-28

Documentation-only patch. Runtime behavior, performance and the public CLI/MCP surface are unchanged.

### Added
- **[Disclaimer](DISCLAIMER.md)**. Add a bilingual risk notice and limitation-of-liability page, link it from both READMEs, the safety guide, security policy and docs index, and include it in the source distribution and offline build kit.

### Changed
- Clarify the criminal-law context in [docs/SAFETY.md](docs/SAFETY.md), recommend zero-intrusion key and snapshot paths, and add a conservative-use note to both READMEs.
- Neutralize public architecture diagram wording (local read/sync, local keys, SIP unchanged) so public surfaces avoid decryption and client-specific terminology.
- Update README, skill and plugin demo pins to PyPI `0.10.1`.

## [0.10.0] - 2026-12-28

This release adds live call transcripts on macOS, offline tools for reviewing messages and orders, a read-only starting point for agents and a documented safety scope for local reads.

### Upgrading
- Stop background sync and quit MCP clients before upgrading. Restart them afterward. The default MCP catalog still has 50 tools. Clients should use the input schemas in `tools/list` because calls with unknown fields now fail validation.
- For Streamable HTTP, set `--toolsets`, `--core-only`, `--read-only` and `--demo-dir` on the server. Client setup now rejects these options. A client entry named with `--demo` can still point to a real server. Verify `demo_mode=true` before trying sample queries.
- On macOS, `call-assistant` now defaults to silent routing. It requires BlackHole 2ch and a driver providing ChatVault Mic and ChatVault Mic Feed. The package does not include this driver. To play replies aloud, choose `--route speaker` explicitly. It starts at 40% volume. WeChat does not support the old two-loopback route.

### Added
- **[First query check](docs/CONFIG.md#first-connection)**. Run `chatvault-mcp demo --check` to verify a temporary read-only MCP connection and a sample search without configuring a client. Add `--json` for a machine-readable result.
- **[Call agent](docs/CONFIG.md#call-agent)**. With GPT-Live, use `--agent FILE` to share public facts, type directions during a call or save local follow-ups. Each permission is off by default. Review tasks with `calls --tasks`.
- **[Safety scope and talking points](docs/SAFETY.md)**. Document the local SQLCipher data scope, key access methods, account-safety practices, trademark disclaimer and answers for reviewers. The Chinese and English READMEs now link the page and state the project is unofficial.
- **[Call assistant](docs/TOOLS.md#call-assistant-on-macos)**. Run `call-assistant --check-audio` to check devices and the silent mic/feed pair without switching devices or contacting a model. You still answer and hang up manually. On supported Macs, `--wait` detects microphone activity and stops the assistant on hang-up.
- **Live transcripts**. Follow both speakers in a local browser with `--view`. Use `--save-transcript` to save text and metadata on the Mac and `calls --transcripts` to reopen them.
- **Optional live voice**. The default engine runs locally. With the `live` extra, `--engine openai-live` streams all captured audio to OpenAI and may incur charges. Obtain consent and pause other audio first. Sessions default to 240 seconds and report estimated cost.
- **[Visible chat OCR](docs/VISION_FALLBACK.md)**. On macOS 14 or later, `vision` reads text visible in one chat window using Apple Vision. It requires Xcode Command Line Tools and screen recording permission. It cannot read offscreen history.
- **[Local triage](docs/LOCAL_TRIAGE.md) and [order workflows](docs/WORKFLOW.md)**. Filter JSONL messages into metadata-only alerts with duplicate suppression. Review and approve proposed order changes before exporting them to JSONL or CSV. Messages cannot approve changes.
- **[Memory graph](docs/MEMORY_GRAPH.md)**. Run `graph update` to index relationships, topics and facts from a local snapshot. MCP access is opt-in.
- **[Encrypted snapshots](docs/E2E_SYNC.md)**. Use `e2e-sync` to share a static export through a local relay. Review every file, including hidden ones, before sharing. Anyone with the passphrase can read the entire snapshot. Restoring it leaves live databases untouched.
- **[Linux background sync](docs/CONFIG.md#linux-and-windows-background-sync)**. Run the polling watcher as a systemd user service. Use `daemon install --print-only` to preview the unit before installing it.
- **[Media exports](docs/MEDIA_JOBS.md#sticker-messages-and-shared-notes)**. Export cached stickers from messages and attachments from shared notes.

### Changed
- The [Chinese README](README.md) and [English README](README_EN.md) now walk agents through a first query on fictional chats with ten read-only tools. The `open_loops_triage` prompt suggests only tools the server advertises.
- Windows and Linux are in testing. Checks covered core sync on Windows 11 ARM64 with WeChat 4.2.2.13. On Ubuntu 24.04 ARM64 with WeChat 4.1.13.29, checks covered incremental sync and reading messages after a restart.

### Fixed
- Sync handles preallocated databases, recovers after interrupted writes and detects replaced recall files even when size and timestamp stay the same. Thanks to @congpeijun for the database page count fix (#121).
- Timeline pages use indexed lookups. Hybrid search now removes duplicate hits from rankings and falls back to keyword search when embedding dimensions differ.
- Uncertain send receipts are held for verification to prevent duplicate sends. Failed snapshot restores clean up partial output.
- Codex setup preserves emoji in paths. Redirected CLI output uses UTF-8 on systems with legacy code pages.

## [0.9.2] - 2026-12-26

This release makes reads faster on large archives and returns more message details. New tools and service account messages are opt-in.

### Upgrading
- Stop background sync and quit MCP clients first, then upgrade and restart them.
- If you start the server with `--toolsets read`, `moments`, `social`, `core` or `all`, the new opt-in tools appear there. The default list of 50 tools does not change.

### Added
- **Moments interactions:** The opt-in tool `wechat_core_moments_interactions` lists the likes and comments in your Moments notifications. Enable it with `--toolsets moments`, `social`, `core` or `all`. The default catalog stays at 50 tools. Interactions are left out when the author, the actor or the person replied to is hidden. Thanks to @lidongjun2004 (#98).
- **Group signups and friend requests:** The opt-in tools `wechat_core_solitaires` and `wechat_core_friend_requests` read group signup lists (群接龙) and friend requests from the local archive. Enable them with `--toolsets read`, `core` or `all`. A signup is left out when any participant is hidden. Thanks to @lidongjun2004 (#99).
- **Richer Moments posts:** Posts and search now include shared link titles, descriptions and cleaned links, Channels cards and place names (#98).
- **More message details:** Transfers, red packets, mini programs, group announcements, pats and merged forwards now return their details as separate fields (#97).
- **Voice transcripts already made by WeChat:** Reads and search include the transcript WeChat stored for a voice message, without transcribing it again. Run a full index update once to add older transcripts to the index (#97).
- **Service account messages:** Set `CHATVAULT_INCLUDE_BIZ_MESSAGES=1` for the sync and reader processes to read and search service account messages, including template cards such as payment notices and multi-article pushes. This is off by default. The hide list checks the whole card (#96).

### Fixed
- **Voice transcription finds Homebrew's `whisper-cli`** when a desktop app starts the server without Homebrew on its `PATH` (#99).
- **Timeline search finds every match:** It no longer skips matches in other chats after a long run of filtered messages in one chat, and pages no longer stop at a scan cap.

### Changed
- **Faster search, timeline and statistics on large archives:** On an archive of 2.4 million messages, joint search dropped from 2.7–10.5 to 0.2–1.6 seconds and the first timeline page from 2.5 to 0.9 seconds, with identical results. A timeline search without any match still reads the whole range, which takes about 11 seconds on that archive. Use `since` to narrow it.

## [0.9.1] - 2026-12-26

This release fixes privacy leaks in the hide list. Upgrade if you use one.

### Upgrading
- Stop background sync and quit MCP clients first, then upgrade and restart them.
- The first sync rebuilds each database once. An archive of 1.85 GiB took 9 to 15 seconds. Keep about 3 GiB of disk space free.
- Some media jobs that were in progress need to be started again.
- Getting the database key on a new WeChat 4.2.2 installation has not been verified. Existing keys keep working.

### Security
- **The hide list now covers every read path:** 0.9.0 could still show content from hidden people in merged forwards, CLI favorites, Moments likes and comments, recalled messages, search hits, events, media listings, statistics and group notices such as pats, joins and invites. MCP, REST, CLI, exports, triggers and indexes now apply the same rules. A merged forward that includes a hidden person is replaced by a placeholder. With a hide list set, visible forwards lose their original title and summary, and a session preview is omitted when its last sender cannot be identified. Counts that could reveal hidden activity are omitted. A regression suite fails when a new output is added without a privacy check.
- **Hide list changes apply without a restart.** If the configuration cannot be read or is invalid, reads are refused until it is fixed.
- `--read-only` no longer writes to the delivery ledger or configuration, exports files or derives media. It may update the local decrypted copy, sync state and recall archive.

### Fixed
- **Message paging, order and totals:** Pages no longer skip or repeat messages when recalls, hidden people, noise filtering or `max_chars` are involved. Session search covers all sessions instead of the first 5,000. Statistics and unread counts match the visible messages.
- **Joint search with a hide list ranks and pages only what is visible:** Hidden items no longer shift ranks, repeat across pages or cut results short. A favorite saved from a group is found by its group or its speaker. If one index is unusable, the other still answers and the response says why.
- **Timeline search can page on after a bounded scan** instead of ending there. `meta.truncated` stays true when a long chat may still hold unread matches.
- **Searches no longer fail while a sync replaces a database.** If the database keeps changing, MCP returns the retryable error `snapshot_unstable` and REST returns 503 with `Retry-After`.
- **Triggers deliver reliably:** Messages that arrive up to 300 seconds late are no longer missed, failed actions retry up to eight times over about ten minutes, and progress survives restarts. A crash can repeat one action, so deduplicate webhooks by `event_id`. Old messages are not sent again after upgrading.
- **Moments and favorites:** More posts, cached images, comments, notes and nested chat records parse correctly. Private tokens are removed from shared links. Favorites totals and pages are exact, and `from_user` and `chat` no longer swap the speaker and the group.
- MCP tool errors are reported as errors, missing sessions return a recovery hint, and invalid cursors return `invalid_cursor`.
- **Sync no longer misses or mixes writes while WeChat is running:** Each snapshot now comes from one consistent database state, including during WAL resets, checkpoints and rolled-back transactions. Changes are detected by comparing with the last snapshot, so clock changes no longer hide them. Interrupted syncs recover, a full disk leaves the previous copy intact, and a busy database keeps the previous copy and reports `source_busy`. The first sync after upgrading rebuilds each database once.
- Locate cached images using message-specific Weixin metadata when the XML checksum differs from the local filename. Preserve XML and hardlink fallbacks on older archives. Recover cached videos only when their size and checksum match the same message variant.
- **Full-size WXGF images:** With a local `ffmpeg` that supports HEVC, WXGF still images decode at their original size, as JPEG or as PNG when transparent. Without it, the local thumbnail is used. Animated WXGF is not supported. OCR retries old empty results once a better local image or decoder is available.
- **Missed local videos, files and voice messages:** Videos and files already on disk are found through checksums and Weixin's resource records, including renamed files and files over 50 MiB. Files without a checksum are reported as possible matches and never returned as verified content. Opus voice messages with the extended header now decode.
- **Corrupted image endings:** Some cached JPEGs with a checksum trailer were decoded with a wrong key byte. The trailer is now verified.
- `wechat_core_media_inbox` and `wechat_core_media_retention` read far less from disk, and add `missing`, `unverified` and `hash_budget_exhausted` so unchecked files are not reported as lost.
- **`doctor` no longer implies WeChat is closed when it hides its window:** WeChat 4.2.2 can drop its main window from the macOS window list. `doctor` now says window capture cannot be checked, lists the possible causes, and states that reading, syncing, and searching local chats are unaffected.
- **Messages with trailing NUL bytes parse correctly:** Many quoted replies, links, files, mini programs and videos were stored with a trailing NUL that broke XML parsing. Quoted replies now link to the original message, videos show their sender, and stickers, pats, recalls, sign-up lists and group announcements get readable summaries.
- **Setup protects existing MCP client configuration:** Reruns update ChatVault's own entries, keep your `--read-only`, `--toolsets`, `--config` and custom fields, and create a backup. Unrelated same-named entries, looser restrictions and incompatible old options need `--replace` or your confirmation. Read-only folders give a clear error, and `--demo` never touches your real account.
- **Linux data discovery** finds localized Documents folders, home-folder and Flatpak data directories.

### Changed
- `wechat_core_messages` cursors are now opaque and stop working when the server restarts or the filters change. Omit the cursor to start again. `offset` still works.
- READMEs, docs and bundled skills match the current CLI, MCP, REST and configuration behavior, with a test that guards against drift. Windows and Linux still require you to bring your own key and have not been verified with a real client.
- CI uses one macOS runner per run instead of two and Node.js 24 actions.

## [0.9.0] - 2026-12-26

### Added
- **Composable MCP `--toolsets` & fail-closed `--read-only` (#52, #71):** Partitioned all 50 main MCP tools (40 core + 10 legacy) into disjoint atomic toolsets (`read`, `search`, `favorites`, `moments`, `recalls`, `media`, `outbound`, `admin`, `legacy`) and curated presets (`minimal`, `triage`/`default`, `social`, `ops`, `core`, `all`) with double fail-closed `readOnlyHint` enforcement via `--read-only` / `CHATVAULT_MCP_READ_ONLY` and `setup` wizard integration.
- **Zero-round-trip inline media enrichment (`enrich_media`) (#55, #72):** Added `enrich_media="none"|"cached"|"auto"` and bounded `max_enrich` to `wechat_core_messages`, `wechat_core_unread`, `wechat_core_context`, and `wechat_core_timeline`, backed by batched `MultimodalIndex` lookups and budgeted on-demand OCR/STT/document extraction with cache write-through.
- **Group reply thread reconstruction & noise filtering (#54, #76):** Added 64-bit exact `<refermsg>` `svrid` threading (`src/chatvault_mcp/db/threads.py`), `wechat_core_threads`, `GET /api/chats/{username}/threads`, `chatvault-mcp threads`, and conservative `exclude_noise` filtering across MCP, REST, and CLI.
- **Local contact relationship graph & personal CRM signals (#59, #78):** Added direct-SQL `RelationshipAnalyzer` (`src/chatvault_mcp/db/relationships.py`), `wechat_core_relationships`, `GET /api/relationships`, and `chatvault-mcp relationships` with dormancy, reciprocity, shared groups, co-mentions, artifact rollups, and zero-leak `PrivacyPolicy` filtering (`<250ms` on 2.4M-message databases).
- **Incremental watermark-tracked Obsidian Vault sync (#56, #74):** Added `src/chatvault_mcp/reports/obsidian_sync.py` with `0600` per-session atomic watermark persistence, same-second `last_second_ids` deduplication, strict no-op idempotency, fenced managed blocks preserving manual notes/frontmatter, content-hash media deduplication, `Clippings/`, and `--all-favorites`.
- **MCP Elicitation for outbound send & full progress coverage (#57, #79):** Added capability-checked `ctx.elicit()` interactive send confirmation (`src/chatvault_mcp/mcp/elicitation.py`) showing exact unredacted body, recipient, and sending account (`>1500` chars falls back safely to `awaiting_approval`/`draft_only`; `-32600` fails closed; 120s timeout), plus MCP progress/cancellation on `wechat_core_import_zip`, `wechat_core_media_export`, and `wechat_core_moments_image_export`.
- **Cross-platform `setup_wizard`, `.mcpb` manifest & Pillow fallback (#58, #77):** Added OS-aware client path detection (macOS/Windows/Linux), Windsurf and OpenClaw targets, loopback-validated `--transport streamable-http`, `mcpb/manifest.json` bundle metadata with env-var wiring checks, and Pillow `ImageContent` resize fallback alongside macOS `sips`.

### Security & Hardening
- **Hardened legacy SSE & single-account Streamable HTTP (#50, #73):** Enabled loopback `Host`/`Origin` DNS-rebinding checks and `0600` Bearer authentication by default on legacy SSE (`:8301`, with explicit `--insecure-no-auth` escape hatch and deprecation notice), enabled single-account Streamable HTTP (`/mcp`) with cross-platform Windows-safe token reading, and added `serve --mode all` HTTP transport wiring.
- **Spotlighting & cross-session `ToxicFlowGuard` (#53, #80, #78):** Enabled default-on `envelope` Spotlighting (plus `--spotlighting-mode delimited` with per-call 128-bit nonce and `--no-spotlighting` opt-out), Unicode BiDi/zero-width/padding sanitization preserving ZWJ emojis, and cross-session read-to-send exfiltration guardrails (exempting `filehelper` and same-session replies, and forcing `awaiting_approval` even on elicitation-capable clients), covering all read/search/media/threads/relationships tools.
- **Nested `<refermsg>` zero-leak privacy scrubbing:** Hardened `PrivacyPolicy.filter_message` with balanced `<refermsg>` scanning, bounded iterative HTML unescaping, full `<fromusr>`/`<chatusr>`/`<displayname>` checking, and nested `[回复 ...]` speaker scrubbing, and prevented `format_message_for_agent` (`depth >= 1`) from re-inlining grand-quoted third-party content.

### Changed & Fixed
- **CI speed & test concurrency (#70):** Added PR workflow `concurrency` cancellation, `astral-sh/setup-uv@v6` caching, `pytest -n auto`, and macOS `max-parallel: 1`; fixed cyclic-GC `RLock` deadlock in `platform/fs.py`, xdist fixture locking, and `test_receipt_stdio.py` timing race.
- **macOS Desktop Chat 4.2.2 (build 270861) compatibility verified:** Verified identical code signing/entitlements (`flags=0x10000(runtime)`), `doctor`/`setup_wizard` `4.2+` detection, all 8 LLDB key-hook symbol resolutions on a live running 4.2.2 process, and post-login live read-only checks (25/25 existing SQLCipher DB keys preserved without re-extraction, SQLite schemas compatible across `contact.db`/`session.db`/5 `message_*.db` shards with `HistoryReader` + `RelationshipAnalyzer`, and live incremental sync picking up newly arrived messages in `~155ms`). Also confirmed macOS Desktop Chat `4.2.2`'s main chat window is excluded from `CGWindowListCopyWindowInfo`/`SCShareableContent` screen capture while visible via Accessibility.
- **Verification harness alignment:** Updated `.agents/skills/verify-chatvault-mcp` for the 50/40 MCP tool surface (`8/8` sandbox E2E features and `live-audit` passing).

## [0.8.1] - 2026-12-25

### Changed
- **Neutral public wording and refreshed diagrams:** Public README/intro text, 8 architecture/multi-account SVGs, package metadata, and docs now use `Desktop Chat 4.x` / `桌面聊天客户端 4.x`, `On-device` / `本地运行`, and a technical-fingerprint line without platform brand wording.
- **Legacy PyPI deprecation package:** Added `legacy/popcornnn-wechat-mcp` (version `0.8.1`) depending on `popcornnn-chatvault-mcp==0.8.1`; old `wechat-mcp` / `popcornnn-wechat-mcp` commands map to the new CLI, and pip upgrades preserve the `wechat_mcp` import alias.
- **Compatibility unchanged:** Legacy MCP tool names, resource URIs, response schemas, CLI aliases, and environment fallbacks remain available.

## [0.8.0] - 2026-12-25

### Changed
- **Brand and package rename to ChatVault MCP:** Renamed the project brand to **ChatVault MCP**, GitHub repository to `Popcornnnnnnnn/chatvault-mcp`, PyPI package to `popcornnn-chatvault-mcp`, primary CLI to `chatvault-mcp`, Python module to `chatvault_mcp`, and environment variable prefix to `CHATVAULT_*`. Renamed bundled skills (`skills/chatvault-mcp`, `skills/chatvault-mcp-setup`, `.agents/skills/verify-chatvault-mcp`) and plugins (`plugins/chatvault-mcp`).
- **Backward compatibility retained:** Kept legacy CLI aliases (`wechat-mcp`, `popcornnn-wechat-mcp`), a `wechat_mcp` Python import shim, `WECHAT_*` environment variable fallbacks, and existing MCP tool names (`wechat_core_*` / `wechat_*`) and MCP server IDs unchanged for API compatibility.
- **CI:** Pull requests and `main` run macOS tests on Python 3.10 and 3.13. Python 3.11 and 3.12 run daily. Lint and packaging run on Ubuntu. Tagged releases check the version, build, and publish without repeating the full pytest suite.
- **Weixin 4.2.1 read path:** Document a local read-only check of Weixin 4.2.1 build 270604. `doctor` passed, and Moments cache paths `business/sns/bkg` and `cache/.../Sns/Video` are still present.
- **4.2+ outbound default:** Document official iLink plus `send --stage` as the default send path. Desktop `wxsend` stays on 4.0/4.1.

## [0.7.0] - 2026-12-10

### Added
- **Windows Phase 1 portability & `windows-latest` CI:** Guarded POSIX-only calls and permissions, adopted SQLite URI file paths, added Windows `Documents\xwechat_files` and registry storage discovery, guarded optional `pilk` imports, and enabled `windows-latest` CI testing covering pure-Python SQLCipher 4 decryption, BYOK key import, multi-shard queries, REST API, MCP server, `demo`, and wheel smoke checks (#32, #33).
- **Cross-platform `platform/` seams & `crypto/kdf.py`:** Extracted `src/wechat_mcp/platform/` (`paths.py`, `fs.py`, `secrets.py`, `notifier.py`, `process.py`) and standalone `src/wechat_mcp/crypto/kdf.py`, cut reverse module dependencies, and added interruptible polling fallback when `kqueue` is unavailable (#33, #37).
- **macOS live verification skill & harness:** Added `.agents/skills/verify-wechat-mcp` with feature checklists and a live end-to-end verification harness aligned with `main` (#31, #36).

### Changed
- **Key management decomposition:** Decomposed `src/wechat_mcp/crypto/passphrase_keys.py` into `src/wechat_mcp/crypto/byok_import.py` and `src/wechat_mcp/platform/macos/shadow_bootstrap.py`, extracting the inline LLDB shadow script into lintable `src/wechat_mcp/platform/macos/lldb_shadow_script.py` (#35).
- **Documentation:** Updated `README.md` and `README_CN.md` with honest Windows Phase 1 support boundaries and caveats, fail-closed `privacy_scope` coverage, and corrected `popcornnn-wechat-mcp[media]` install extra naming.

### Security & Hardening
- **Unified fail-closed `privacy_scope` & concurrency lock hardening:** Consolidated canonical privacy metadata resolution and filtering into `src/wechat_mcp/privacy_scope.py` across MCP (including `group_digest`), REST (returning HTTP `503` on unreadable privacy metadata), `open-loops`, and CLI `find`; hardened concurrency locks across `MultimodalIndex`, `SenderResolver`, and `RecallArchive` (#34, #37).

### Fixed
- **P1 privacy, shard, config, and CLI/doctor fixes:** Guarded `moments_cache_export` with privacy filtering, fixed `TimelineReader` to read overflow shards, redacted `summary_api_key` in `Config.to_dict()` (`summary_api_key_configured` boolean), moved `find_wechat_pid` into `platform/process.py` (Windows-safe, returns `None` on Windows), fixed `popcornnn-wechat-mcp[media]` hints in `doctor`, and hardened sync, triggers, and shard edge cases (#32, #33, #37).
- **Recall watcher:** `sync --watch` waits the full `debounce_ms` instead of capping that sleep at 1 second, and recall scans skip databases whose file signature has not changed. `Tuple` is imported for those signature annotations so Ruff F821 passes (#39).

## [0.6.0] - 2026-12-09

### Added
- **Pure-offline loopback embeddings & RRF hybrid search:** Added stdlib-only `src/wechat_mcp/db/embeddings.py` supporting loopback-only (`127.0.0.1`, `localhost`, `[::1]`) Ollama (`/api/embed` + `/api/embeddings`) and OpenAI (`/v1/embeddings`) embedding servers with L2-normalized `float32` SQLite storage (`index_embeddings`), cosine search, Reciprocal Rank Fusion (`rrf_fuse`), and graceful lexical fallback, exposed via `wechat-mcp index --embed`, `find --mode/--semantic`, REST `/api/index/search?mode=`, and `wechat_core_search_all(semantic=True)` (#27).
- **Cross-session Open Loops tracker & triage workflow:** Added `OpenLoopsTracker` (`src/wechat_mcp/db/open_loops.py`) with WeChat 4.x `_4hex` container `self_wxid` normalization (`wxid_xxx_f1a6` -> `wxid_xxx`), tracking unanswered DM questions, unaddressed group `@mentions` (`<atuserlist>` and `@name`), and open commitments with closure suppression; exposed via `wechat-mcp open-loops`, `GET /api/open-loops`, `wechat-core://open-loops` / `wechat-core://open-loops/{days}` MCP resources, and the `open_loops_triage` prompt while preserving the exact 48/38 MCP tool count (#28, #29).
- **Config-driven read-only watch triggers:** Added `WatchTriggerEngine` (`src/wechat_mcp/watcher/triggers.py`) supporting keyword/regex/sender/session/`mentions_me` rules with cold-start cursor seeding, per-session cooldown/dedupe, strictly read-only `notify` / loopback `webhook` / `0600` `archive_file` / `log` actions, `wechat-mcp triggers check --dry-run`, and `wechat-mcp sync --watch --triggers` integration (#28, #29).
- **Document text extraction & native MCP `ImageContent`:** Wired `doc_parser.py` into `msg/file/` disk fallback, `wechat_core_media_export(extract_text=True)`, and `wechat-mcp index --files` (Apple PDFKit, OOXML, plain text); added bounded macOS `sips` resize/transcode and native MCP `[TextContent, ImageContent]` return via `wechat_core_image_derive(return_image=True, max_dimension=1280)` (preserving `structured_output=False` across Python 3.10–3.13 FastMCP) (#26).
- **REST parity & uniform `PrivacyPolicy`:** Added `GET /api/unread`, `GET /api/recalls` (supporting both `chatroom` and `session` filters without creating empty archive DBs, matching [wechat-send-bridge v0.3.0](https://github.com/Popcornnnnnnnn/wechat-send-bridge/releases/tag/v0.3.0) mobile commands), and enforced `PrivacyPolicy` consistently across all REST endpoints (#27, #28, #29).

### Hardening & Fixes
- Added `_is_valid_adhoc_signed_bundle()`, `inspect_shadow_bootstrap_risks()`, WeChat 4.2 OpenSSL/BoringSSL/SQLCipher `PKCS5_PBKDF2_HMAC` / `EVP_CipherInit_ex` / `sqlite3_key` / `sqlite3_key_v2` LLDB hooks, and shifted `codec_ctx` offset probing in `MachVMScanner.scan_codec_contexts()` (#26).
- Hardened `WatchTriggerEngine` against historical alert storms on newly discovered sessions, verified symlink checks before `archive_file` directory creation, cached `PrivacyPolicy` name indices in `wechat_core_search_all`, and unified `_build_api_meta_map` + `has_more` saturation handling on `/api/index/search` (#29).

## [0.5.1] - 2026-12-08

### Added
- Live Mach VM `codec_ctx` scanner (`MachVMScanner.scan_codec_contexts`) via pure-ctypes `mach_vm_region_recurse`, with self-contained 32-byte WCDB 2.x XOR-mask recovery from `keyspec` parity (`_recover_codec_key_candidates`) to extract live WeChat 4.1 keys without restarting or re-logging in (#24).

### Fixed
- Pure-Python macOS `UF_IMMUTABLE` (`uchg`) flag clearing (`_clear_immutable_flags`) before stale shadow-bundle removal, immediately after `ditto --noqtn`, and on error cleanup in `ShadowWeChatBootstrap.prepare_shadow_app`, plus redacted first-line `stderr` surfacing on `CalledProcessError` (#23).

### Changed
- Refreshed `README.md`, `README_CN.md`, and `skills/wechat-mcp-setup/SKILL.md` with live PyPI install commands (`popcornnn-wechat-mcp`), WeChat 4.1 `Mach VM` support, and top-level `v0.5.0` continuous sync, `--core-only`, draft staging, and key auto-heal highlights.

## [0.5.0] - 2026-12-08

### Added
- Continuous `kqueue` incremental sync daemon mode (`wechat-mcp sync --watch` supporting `--core-only`, `--debounce-ms`, `--fallback-interval`, `--full-sync-interval`, and aggregate `--status-file`), cross-process `flock` serialization, nanosecond `is_stale`, O(1) stat/inode shard & sender cache auto-invalidation, and MCP pre-query incremental auto-sync (`WECHAT_MCP_AUTO_SYNC`, `WECHAT_MCP_AUTO_SYNC_INTERVAL`) (#20).
- Fast read-only per-DB Page 1 HMAC health verification in `wechat-mcp doctor`, optional Keychain/0600 account passphrase storage with automatic single-DB salt-rotation self-heal during sync (`keys --save-passphrase` / `--clear-passphrase`), and built-in macOS LaunchAgent daemon management (`wechat-mcp daemon install|status|uninstall`) (#21).
- Standalone `skills/wechat-mcp-setup/SKILL.md` interactive onboarding skill, one-sentence agent setup prompts in README, `--interactive` plain-language outbound explanations, and WeChat `4.2+` GUI automation guard (#19).
- Outbound `iLink` bridge alignment and setup UX polish (#18).

### Security
- Enforced `/usr/bin/security -i` stdin-pipe passphrase writes (zero secret in process `argv`), isolated Keychain probes from sandboxed tests, symlink & NUL-byte guards on Page 1 HMAC health verification, and shared `cross_process_file_lock` across key extraction and auto-heal writes (#21).

## [0.4.1] - 2026-12-08

### Fixed
- Match the case-sensitive Official MCP Registry GitHub namespace (`io.github.Popcornnnnnnnn/wechat-mcp`) in `server.json` and the `README.md` `mcp-name` ownership marker so `mcp-publisher publish` passes PyPI package verification.

## [0.4.0] - 2026-12-08

### Added
- No-SIP shadow passphrase bootstrap (`wechat-mcp keys --shadow-bootstrap`), BYOK / external key discovery and import (`--discover-external`, `--import`, `--passphrase-file`, `--passphrase-hex`), LLDB mode/PBKDF hooks, cross-session `TimelineReader` (`wechat_core_timeline`), `LiveSQLCipherPool`, configurable `PrivacyPolicy` filtering/redaction across MCP/CLI/REST, and packaged `skills/wechat-mcp` agent skill (#10).
- Agent-UX formatting and resolution upgrades across MCP/API/CLI: compact message mode (`compact=True`), latest-first window (`latest=True`), fuzzy session resolution (`wechat_core_resolve_session`), chronological context anchoring (`wechat_core_context`), unread summary (`wechat_core_unread`), V2 image key `crashinfo` fallback, and zero-write recall scanning (#11, #13).
- Zero-SIP WeChat 4.1.13+ merge-forward ZIP importer (`wechat_core_import_zip`, `wechat_core_imported_search`), `OPUS_RAW_V1` voice decoding, rich XML/document/emoticon parsing, evidence verifier, zero-dependency HTML/CLI reports, style distillation, and private Obsidian/CSV exporters (#12).
- `WECHAT_MCP_CORE_ONLY` / `--core-only` toggle exposing the slim 38-tool `wechat_core_*` set (vs 48 tools with legacy aliases), `wechat-send-bridge` draft staging (`draft_only=True`) with symmetric `STAGED` ledger reconciliation and HTTP 202 approval handling, and on-demand single-item Apple Vision OCR (`wechat_core_image_derive(ocr=True)`) and local STT (`wechat_core_audio_derive(transcribe=True)`) (#15).

### Fixed
- Cold-start zero-write safety and clearer `doctor` reporting explaining V2 image key gaps instead of bare `not_found` (#14).
- Sender SQL pushdown, WeChat 4.2 LLDB key extraction hardening, `RecallArchive` latest scan sorting, and XML redaction / malformed-XML sanitization (#11, #13).

### Security
- Enforced `PrivacyPolicy` redaction/hide-list checks consistently across MCP/CLI/REST tools, stripped credentials/userinfo from extracted URLs, and hardened symlink and path-traversal checks across ZIP import and private exporters (#10, #12, #13).

## [0.3.0] - 2026-12-07

### Added
- Incremental FTS5 chat indexing CLI flag (`wechat-mcp index --chats [--session ID] [--limit N]`) and `--kind chat` filtering on `wechat-mcp find`, integrated with `wechat_core_search_all(include_index=True)` and `wechat-core://index/stats`.
- Lazy `ShardManager` `TEMP VIEW` creation (only materializing views on demand) and overflow attachment support beyond SQLite's 10-`ATTACH` cap for full multi-shard accounts (`list_all_chat_tables()`).
- Full-history fallback pagination in `search_messages` past the initial 500-row scan window across sharded tables.
- Incremental WAL frame replay in `decrypt_database` for faster re-sync on large databases, plus batched/cached Apple Vision OCR extraction.
- PyPI package rename to unclaimed `popcornnn-wechat-mcp` while preserving dual CLI scripts (`wechat-mcp` and `popcornnn-wechat-mcp`), MCP Registry manifest (`server.json`), and OIDC Trusted Publishing support in `.github/workflows/release.yml`.
- 4-Python (`3.10`–`3.13`) macOS CI matrix, Ruff lint gate, standalone sanitization verification, `CONTRIBUTING.md`, `SECURITY.md`, and issue/PR templates.

### Security
- SSRF and redirect validation (DNS/literal IP checks, private/loopback/link-local blocking) for Moments/Summary outbound HTTP fetches.
- Multi-frame `zstd` and `zlib`/`gzip` bounded streaming decompression to prevent memory-exhaustion bombs.
- Strict path, symlink, and NUL-byte traversal guards in `MediaManager`, safer `sudo` `keys.json` ownership handling, Mach VM alignment/deallocation hardening, and deterministic resource cleanup in `RecallArchive`, `EventJournal`, `kqueue` watchers, and FastAPI lifecycle.

## [0.2.3] - 2026-12-07

### Added
- Defense-in-depth outbound send guardrails (`SendSafetyPolicy` + atomic SQLite `OutboundLedger` claims in `BEGIN IMMEDIATE`): allowlist-first target enforcement, group & XML blocks, rate limits, sliding-window quotas, duplicate/broadcast dedupe, optional quiet hours with `ReplyEngine` jitter, auto-pause circuit breaker, and human approval queue (`wechat-mcp send-queue`).
- Companion open-source macOS UI bridge reference ([Popcornnnnnnnn/wechat-send-bridge](https://github.com/Popcornnnnnnnn/wechat-send-bridge)) with Vision OCR header verification and `flock` serialization.

## [0.2.2] - 2026-12-07

### Added
- Isolated synthetic sandbox (`wechat-mcp demo --dir ... --reset --clean --json`) and `wechat-mcp mcp --demo` mode with zero SIP or real data requirements.
- Guided onboarding checklist and MCP client configuration helper (`wechat-mcp setup`) supporting `claude-desktop`, `cursor`, `claude-code`, `codex`, and `antigravity` (`--print`, `--write` with `.bak` backup, `--demo`, `--core-only`).
- Blank-`HOME` end-to-end CLI and live FastMCP stdio JSON-RPC test suite (`tests/test_clean_env_e2e.py`) and macOS GitHub Actions CI workflow.
- LINUX DO community link in `README.md` and `README_CN.md`.

### Fixed
- Demo subpath symlink/path traversal guards, `--reset` directory safety, setup path resolution, and CI watcher debounce test stability.

## [0.2.1] - 2026-12-07

### Added
- Read-only diagnostic suite (`wechat-mcp doctor [--strict] [--json]`) checking WeChat.app, Full Disk Access, SIP/LLDB readiness, `keys.json`, decrypted snapshots, media decoders, multimodal index, and outbound send scope.
- Offline V2 `.dat` image AES/XOR key derivation from local `kvcomm` metadata (`wechat-mcp keys --image-keys-only`).
- macOS WeChat 4.0/4.1/4.2 compatibility matrix, media caveats, front AI-agent install prompt, and collapsible manual setup in `README.md` and `README_CN.md`.

### Fixed
- Safer atomic `keys.json` merge validation, `doctor` diagnostics, and media crypto error handling.

## [0.2.0] - 2026-12-07

### Added
- Pre-meeting person dossier (`wechat-mcp dossier`, `GET /api/dossier/{contact}`, `wechat-core://dossier/{contact}` resource, and `pre_meeting_brief` prompt) across DMs, shared groups, Moments, shared files, recalls, and Favorites.
- WeChat Favorites (`favorite.db`) parser (`wechat-mcp favorites`, `GET /api/favorites`, `wechat-core://favorites`, `wechat-core://favorites/search/{query}`).
- Private SQLite FTS5 trigram multimodal index (`wechat-mcp index`, `wechat-mcp find`, `GET /api/index/stats`, `GET /api/index/search`, `wechat-core://index/stats`, `search_multimodal_recall` and `group_digest` prompts, and `include_index` on `wechat_core_search_all`) with Apple Vision OCR (`/usr/bin/swift`) / Tesseract fallback and optional `whisper-cli` / custom command STT.
- Moments (`sns.db`) reader and ISAAC-64 media decryption (`wechat_core_moments*` tools).
- Local media availability inspection, unchanged export, SILK v3 to 16 kHz WAV decoding (`wechat-mcp[media]` / `pilk`), V1/V2/XOR `.dat` image derivation, and group member directory reads (`wechat_core_group_members`).
- Auto-reply pipeline (`wechat-mcp reply` with `OutboundLedger`, `RuleSet`, `ReplyEngine`, and `CommandTransport`) and hardened optional outbound HTTP send adapter (`wechat-mcp send` and `wechat_core_send_text`).

### Security
- Enforced `Authorization: Bearer` authentication on all REST endpoints (`:8300`) with owner-only `0600` `api-token`, `keys.json`, and exported private media files, plus configured snapshot fallback when live WeChat sources are unavailable.
- Added atomic outbound queue claims, self-`wxid` reply loop guards, URL token/CDN key stripping in Favorites, and single-pass Favorites / index schema hardening.

## [0.1.3] - 2026-11-30

### Fixed
- Skipped automatic recall archive initialization in the MCP server when no configuration is present.

## [0.1.2] - 2026-11-26

### Fixed
- Avoided creating a recall archive directory from the CLI when configuration is missing.

## [0.1.1] - 2026-11-23

### Added
- Daily GitHub Release update notification check (`WECHAT_MCP_NO_UPDATE_CHECK`, `WECHAT_MCP_CACHE_DIR`) and `wechat-mcp upgrade` command (`--check`, `--json`).
- Chinese `README_CN.md` documentation and extracted `docs/CONFIG.md` and `docs/TOOLS.md` reference guides.

## [0.1.0] - 2026-11-22

### Added
- Initial public release under GNU GPL-3.0-or-later (`LICENSE`).
- Pure-Python SQLCipher 4 decryptor (`AES-256-CBC` + `PBKDF2-HMAC-SHA512`), Mach VM / LLDB key capture, and non-blocking 3-tier WAL snapshot sync.
- Multi-shard SQLite `ATTACH` / `TEMP VIEW` query engine with per-shard `Name2Id` mapping and WCDB `zstd` / `zlib` decompression.
- FastMCP server (40 tools: 30 `wechat_core_*` + 10 legacy aliases) with `wechat.core.v1` envelopes, PII redaction, and `wechat-core://events/{group}` push subscriptions.
- FastAPI REST service (`:8300`), `kqueue` vnode file watcher with `EventJournal`, dual-signal anti-recall archive, 4-stage group link summary pipeline, and automated sanitization test suite.

[Unreleased]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.13.0...HEAD
[0.13.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.10.2...v0.11.0
[0.10.2]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.9.2...v0.10.0
[0.9.2]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Popcornnnnnnnn/chatvault-mcp/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.2.3...v0.3.0
[0.2.3]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Popcornnnnnnnn/wechat-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Popcornnnnnnnn/wechat-mcp/releases/tag/v0.1.0
