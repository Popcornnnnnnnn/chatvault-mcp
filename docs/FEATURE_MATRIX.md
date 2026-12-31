# Capability inventory

We target independently observable outcomes. A method name, a mock returning success or an existing report does not establish client parity. No reference binaries, protocol internals or client modifications are required by this plan.

This inventory freezes the public **2.18.0** scope using the [feature list and build table](https://github.com/X1a0He/X1a0HeWeixinPlugin/blob/2.18.0/README.md), [version history](https://github.com/X1a0He/X1a0HeWeixinPlugin/blob/2.18.0/change-log.md) and [release notes](https://github.com/X1a0He/X1a0HeWeixinPlugin/releases/tag/2.18.0). Each section names its source. Related settings with one acceptance scenario share an ID. Additional project requirements are identified separately. Private flags and undocumented version-specific behavior fall outside this inventory.

**How to read it.** The baseline is the source before this project. Local means an independent local path exists, Partial means a subset or a different workflow exists, Gap means no validated equivalent, and Boundary means an explicit product limit. P1–P7 refer to the [roadmap](ROADMAP.md). The final column proposes an acceptance test. See [progress](PROGRESS.md) for actual results. The codes in the Path column specify prerequisites.

- **L** requires authorized local data or synthetic fixtures only.
- **C** requires a supported, version-tested client capability, an unambiguous session and opt-in. Hide or disable it if absent.
- **W** adds explicit authority for the exact external action, scope and payload. Re-check at dispatch. Require a separate decision for destructive or public changes.
- **U** applies to our own interface. **X** means the named automation or modification stays out of scope. An alternative may cover part of the need.

## Connectivity and operations

Source — 2.14, 2.15.2, 2.18 and static behavior of the 2.18 release. Local evidence — [MCP server](../src/chatvault_mcp/mcp/server.py), [ledger](../src/chatvault_mcp/reply/ledger.py), [guardrails](REPLY.md).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| SYS01 | stdio connection and discovery | Local | P1 L | Both tool profiles enumerate, initialize and answer without a client |
| SYS02 | Streamable HTTP alongside legacy SSE | Partial | P2 L | A conforming client initializes, cancels and reconnects. Reject invalid origins and missing authorization |
| SYS03 | Copy client configuration, startup and permission diagnostics | Partial | P2 U | Copy a working profile without a secret. Distinguish disabled, unsupported and disconnected |
| SYS04 | List instances, builds, connection state, login state and MCP switches | Gap | P2 C | Logged-out and disconnected instances are visible but cannot act |
| SYS05 | Per-account enablement, policy, settings and log separation | Partial | P2 C | Disable one account and prove no access or events leak to a second |
| SYS06 | Multiple running instances and notification routing | Gap | P2 C | Route to one eligible instance and reject stale logins and ambiguous matches |
| SYS07 | Force extra client launches | Boundary | X | Respect the supported launch model. Never alter the installed client. See [multiple accounts](ROADMAP.md#multiple-accounts-and-client-launches) |
| SYS08 | Operation identity, deduplication, receipts and recovery | Partial | P1 L | Crash after dispatch, reopen and inspect the same key without resending |
| SYS09 | Event subscriptions, cancellation and gaps | Partial | P2 L | Resuming a cursor yields the next event or a visible gap, scoped per account |
| SYS10 | Long-running export jobs, progress and cancellation | Gap | P4 L | A canceled job leaves no completed artifact and can be inspected after restart |
| SYS11 | Separate read, write, media and conversation grants | Partial | P2 C | Revoking write access leaves permitted reads intact and blocks queued dispatches |

**P2 evidence.** The labels above preserve the original baseline. [The eight P2 checks](ACCEPTANCE.md#p2--connection-profiles) cover the new profile, synthetic registrations, two independently running servers and the existing reply adapter boundary. Client-dependent rows still need a separately authorized live provider. See [the guide](COMPANION.md) for the scope of each claim.

## Search and history

Source — 2.14 to 2.18. Local evidence — [tool contracts](TOOLS.md), [reader](../src/chatvault_mcp/db/reader.py) and [tests](../tests/test_mcp_tools.py).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| READ01 | Resolve contacts and chats by name or ID | Local | P2 L | Duplicate names return candidates with stable IDs |
| READ02 | Session list, unread counts, last activity and preview | Partial | P3 L | Compare unread and preview timestamps to a known session snapshot |
| READ03 | Latest messages, time slices, counts, context and paging | Local | P3 L | Empty dates return zero and equal timestamps across shards lose no rows |
| READ04 | Keyword search by conversation, sender, time and type | Local | P3 L | One fixture with matching and excluded records returns only allowed hits |
| READ05 | Global people, groups, official accounts and service accounts | Partial | P5 L | Label each result type and make unsupported categories explicit |
| READ06 | Global chat, file and favorite search | Partial | P4 L | Correlate hits to sources and filter excluded chats before rendering |
| READ07 | Chat export in TXT, JSONL and Markdown with optional media | Partial | P4 L | Parse each export, compare order, distinguish missing files and redact by policy |
| READ08 | Shared message types, including cards, links, locations, apps, music, channels, quotes and forwarded bundles | Partial | P3 L | Each fixture retains type and identity, with safe fallback for unparsed content |

**Service-account history.** `biz_message_*.db` shards are included by default in core sync, history, search, statistics, unread previews and timelines, with template cards and article pushes parsed and filtered by the hide list. Set `CHATVAULT_INCLUDE_BIZ_MESSAGES=0` to exclude them. Relationship analysis and the persistent personal chat index continue to omit service pushes.

## Messages

Source — 2.14, 2.15 and 2.18. Local evidence — [sender](../src/chatvault_mcp/send.py), [transports](../src/chatvault_mcp/reply/transport.py) and [reply engine](../src/chatvault_mcp/reply/engine.py).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| MSG01 | Send plain text and stage drafts | Partial | P1 W | Preserve legacy success and stage responses. Never promote a draft or ambiguous response to sent |
| MSG02 | Text quote reply to an exact message | Partial | P3 W | Two identical messages exist. Only the selected source appears in the native quote |
| MSG03 | Image and video replies with a quote | Gap | P3 W | Verify the source and the submitted attachment separately |
| MSG04 | Mention selected group members in text and replies | Gap | P3 W | Membership refresh rejects a departed member and disambiguates display names |
| MSG05 | Send local images and videos | Gap | P3 W | Revalidate file identity and type at dispatch. Verify the conversation and resulting media |
| MSG06 | Send a file attachment | Gap | P3 W | A changed or oversized file stops before dispatch |
| MSG07 | Send saved stickers | Gap | P3 W | A removed sticker yields an unavailable result without substituting a lookalike |
| MSG08 | Share a contact card with a person or group | Gap | P5 W | Confirm the subject and destination independently |
| MSG09 | Mark a conversation read | Gap | P3 W | Re-read its unread state without changing a second chat |
| MSG10 | Recall an eligible outgoing message | Gap | P3 W | Refuse another sender or expired item. Verify the selected message changed |
| MSG11 | Add a message to favorites | Gap | P3 W | Match the new favorite to the source and report missing resources |
| MSG12 | Pin and unpin a group message | Gap | P5 W | Check role, group and message, require confirmation and read back the pinned state |
| MSG13 | Repeat in place, repeat voice or forward voice | Gap | P6 W | Show destination and supported representation. Do not substitute a file silently |
| MSG14 | Remove client forwarding limits | Boundary | X | Report unsupported limits without splitting to evade them |

**P3 evidence.** [The 13 offline checks](ACCEPTANCE.md#p3--targeted-messages) cover READ02–04, READ08, MSG02–07 and MSG09–11. Four checks exercise the reader. Nine operations run only in the [synthetic action workspace](MESSAGE_ACTIONS.md). Native actions still require authorized client evidence. The MSG01 draft boundary is also tested. The original baseline and the SYS07 launch boundary are unchanged.

## Media and stickers

Source — 2.11 to 2.18. Local evidence — [media manager](../src/chatvault_mcp/db/media.py), [media tests](../tests/test_media.py), [scoped media jobs](MEDIA_JOBS.md) and [the tool catalog](TOOLS.md).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| MED01 | Image preview, original, normal and thumbnail selection | Partial | P4 L | Record the actual variant. Never present a smaller fallback as a verified original |
| MED02 | Read or export cached video and ordinary attachments | Local | P4 L | Compare byte length and digest with the local fixture |
| MED03 | Download a missing original or attachment on request | Gap | P4 C | No network by default. Authorize once, check a new cache artifact or report timeout |
| MED04 | Download status, cancellation, timeout and source changes | Gap | P4 C | A stale reference or changed file cannot complete the wrong job |
| MED05 | Per-person and per-group automatic image, video and file acquisition | Gap | P4 C | Enforce per-type size limits, pause on low space and resume only eligible jobs |
| MED06 | Voice playback bytes and WAV export | Local | P4 L | Decode fixtures with known duration and label unavailable codecs |
| MED07 | Read a transcript already supplied by the client | Gap | P4 C | Label client transcript, local transcription and absence separately |
| MED08 | List and preview saved stickers | Gap | P4 C | Page a large inventory, distinguish missing and duplicate stickers |
| MED09 | Export one, selected or all saved stickers, including animated GIF | Partial | P4 C | Verify animation frames and show item-level failures on batch export |
| MED10 | Inspect and export shared note documents and attachments | Gap | P4 C | Match note revision and item index. Reject an ambiguous file name or length |
| MED11 | Rule-based acquisition of images and video inside shared notes | Gap | P4 C | Apply conversation policy and disk budget to each item independently |

## People and groups

Source — 2.10 to 2.18. Local evidence — [contacts, dossier and group tools](TOOLS.md) and [privacy tests](../tests/test_privacy_scope_and_locks.py).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| PPL01 | Search and select contacts and groups with sections, counts and filters | Partial | P5 U | Duplicate names, malformed fields and empty groups remain distinguishable |
| PPL02 | Visible profile fields, region, gender and labels | Partial | P5 L | Missing fields stay absent and sensitive fields require an explicit selection |
| PPL03 | Enumerate tags, counts and members | Partial | P5 L | Count distinct visible members and page without duplication |
| PPL04 | Create, rename or delete a tag | Gap | P5 W | Verify revision, conflict on an intervening rename and confirm deletion |
| PPL05 | Add and remove tag members in batches | Gap | P5 W | Validate the documented 100-member bound and preserve each partial result |
| PPL06 | Set or clear a remark | Gap | P5 W | Verify contact identity and compare the exact changed field |
| PPL07 | Read and adjust chat-only and both Moments visibility directions | Gap | P5 W | Change one direction while preserving the others |
| PPL08 | Star, unstar, block or unblock a contact | Gap | P5 W | Re-read the selected setting and stop on conflicting state |
| PPL09 | List and accept incoming friend requests | Gap | P5 W | Refuse expired, mismatched or already resolved requests |
| PPL10 | Request friendship by identifier or from group membership | Gap | P5 W | Preview the subject and message. Never repeat an ambiguous submission |
| PPL11 | Delete a friend while retaining local history | Gap | P5 W | Require explicit confirmation of the retention semantics and verify both effects |
| GRP01 | Membership, owner and administrator roles, lookup by name, alias, ID or pinyin | Partial | P5 L | Check role attribution and distinguish duplicate names |
| GRP02 | Shared groups including non-friends | Partial | P5 L | Return only groups visible to the selected account |
| GRP03 | Invite or remove members | Gap | P5 W | Confirm the exact set and retain pending invitations and per-member outcomes |
| GRP04 | Group name and QR code | Gap | P5 C/W | Read codes privately with expiry. Rename only after approval and readback |
| GRP05 | Read and edit plain-text announcements | Gap | P5 W | Refuse rich content loss and stale revisions |
| GRP06 | Join approval and personal group preferences | Gap | P5 W | Check privileges and preserve unrelated settings |
| GRP07 | Leave an ordinary group while retaining history | Gap | P5 W | Refuse ownership ambiguity and verify local history separately |
| GRP08 | Departure detection, custom notices and clickable profiles | Gap | P6 U | Require a complete pair of snapshots. Avoid false notices after a partial refresh |
| GRP09 | Owner and administrator badges with separate color settings | Gap | P6 U | Show correct roles in our own views after role changes |

## Moments and notes

Source — 2.14 and 2.18. Local evidence — [Moments and favorites tools](TOOLS.md), [Moments tests](../tests/test_moments.py) and [favorites tests](../tests/test_favorites.py).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| MOM01 | Account timeline and one person's album | Partial | P5 L | Show whose snapshot was read, age and coverage gaps |
| MOM02 | Post details, media, location, likes, comments and replies | Partial | P5 L | Preserve relationships, visibility and missing metadata |
| MOM03 | Export by time or count, with optional image and video files | Partial | P5 L | Validate manifest against the selected posts and missing variants |
| MOM04 | Like or unlike as self | Gap | P5 W | Verify the actor and post before and after the change |
| MOM05 | Comment or reply to a visible comment | Gap | P5 W | Stop when the referenced comment disappears |
| MOM06 | Publish text, photos or video with audience, labels and mentions | Gap | P5 W | Require exact preview, audience and approval. Never expand visibility on failure |
| MOM07 | Delete an owned post | Gap | P5 W | Reject stale identity and verify removal without repeating the action |
| NOTE01 | Browse, filter and search favorites | Local | P5 L | Verify kind, label and text filters against fixtures |
| NOTE02 | Read a note with attachments and revision identity | Partial | P5 L | Preserve item order, unavailable files and revision changes |
| NOTE03 | Create or edit note text while retaining attachments | Gap | P5 W | Reject stale revision and compare every attachment before and after |
| NOTE04 | Delete a note | Gap | P5 W | Confirm the exact revision and read back absence |
| NOTE05 | Share one note with one friend | Gap | P5 W | Reject group or multi-target substitution and recheck note revision |

## Rules, recall history and alerts

Source — 2.11 to 2.18 and the feature list. Local evidence — [rules](../src/chatvault_mcp/reply/rules.py), [recall archive](../src/chatvault_mcp/watcher/recall.py) and [triggers](../tests/test_open_loops_and_triggers.py).

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| AUTO01 | Standalone local DM and group rules, overrides, defaults and exclusions | Partial | P6 L | Exclusions and self-loop protection win over general rules |
| AUTO02 | Share, clone, split, enable, undo removal and reorder rules | Partial | P6 U | Keep shared edits visible, isolate a clone and execute only the highest priority match |
| AUTO03 | Text, direct mention, group-wide mention and tap triggers | Partial | P6 L | One combined event produces one decision and one operation key |
| AUTO04 | Any, exact, contains, prefix and regex, all/any keywords, exclusions, case and whitespace | Partial | P6 L | Invalid expressions fail closed. Test multilingual input and excluded tokens |
| AUTO05 | Random or sequential candidates with per-peer cursors and toggles | Gap | P6 L | Restart preserves independent positions and skips disabled replies |
| AUTO06 | Ordered text and attachment replies | Gap | P6 W | Persist each part separately. Stop on the first uncertain outcome |
| AUTO07 | Daily time windows, target intervals and per-account, peer or rule delays | Partial | P6 L | Cover midnight, time changes, immediate, fixed and randomized schedules |
| AUTO08 | Searchable decision logs, filtering, status and cleanup by account | Partial | P6 U | Redact payloads and erase one account's logs without invalidating operation keys |
| REC01 | Keep authorized local evidence of own and others' recalls | Partial | P6 L | Separate a system recall notice, missing snapshot and retained local content |
| REC02 | Select text, image, audio, animated sticker, video, location, card and structured types | Partial | P6 L | Include applets, taps, music, files, forwards, quotes and unknown types in fixtures |
| REC03 | Per-chat allow and deny filters | Partial | P6 L | Exclusions prevent storage and display. An unreadable policy prevents collection |
| REC04 | Masks, colors, badges, themes, hints, sender templates and temporary hiding | Gap | P6 U | Use the local archive, undo hiding and remove dependent notices on deletion |
| REC05 | Recall alerts with profile navigation | Gap | P6 U | Resolve a peer without exposing content on a locked screen |
| REC06 | Forward retained content by type to a configured destination | Gap | P6 W | Require authorization by source, destination and type. Treat quoted text, links, channels and bundles distinctly |
| REC07 | Intercept or suppress a native recall | Boundary | X | Never promise recovery of content that the local system did not observe |
| PAY01 | Red packet and transfer arrival and outcome notifications | Gap | P6 U | Use authorized local signals. Hide amounts by default and show unknown outcomes explicitly |
| PAY02 | Scope, title, exclusion, quiet time, templates and forwarding preferences | Gap | P6 U/W | Test DM/group overrides and pause times. External notices require explicit authorization |
| PAY03 | History, statistics, result amounts and cleanup | Gap | P6 U | Require transaction evidence for totals and clear local data selectively |
| PAY04 | Automatic claiming, accepting transfers, self-claiming and simulated delays | Boundary | X | Leave financial decisions and execution with the user. No payment adapter |

## Desktop, links and maintenance

Source — feature list and 2.10 to 2.18. Local evidence — [configuration](CONFIG.md) and [CLI](../src/chatvault_mcp/cli.py). UI work here means independent companion views unless explicitly marked as a client capability.

| ID | Outcome | Baseline | Path | Acceptance scenario |
| --- | --- | --- | --- | --- |
| UI01 | Menu title, localized settings, status prefix, templates, preview and reset | Gap | P6 U | Review Chinese and English separately with long and missing names |
| UI02 | Avatar shape, message times and pinned section placement | Gap | P6 U | Preferences apply immediately in companion lists |
| UI03 | Sidebar and Discover visibility for search, games, channels and mini programs | Boundary | P6 U/X | Filter our navigation only. Do not patch the desktop chat client |
| UI04 | Hide ads and enterprise posts, separate chat and Moments video mute defaults | Gap | P6 U | Apply only in our own viewers. Preserve unclassified items |
| UI05 | Disable long-press voice input inside the desktop chat client | Boundary | X | Leave system input and client gestures unchanged |
| UI06 | Link routing for articles and websites, default browser, side or separate window | Partial | P6 U | Validate schemes, retain a user choice, support per-site import, toggles and counts in companion |
| UI07 | Update checks, about view, cache cleanup and startup diagnostics | Partial | P7 U | Scope checks and cleanup to this project, preserve ledger and user assets |
| UI08 | Change client reporting, safe mode or update enforcement | Boundary | X | Keep client protections and client lifecycle intact |

## Project-specific acceptance

[UI07](ACCEPTANCE.md#p7--maintenance-and-packaging) now has local [owner controls](MAINTENANCE.md) and a per-commit build check. The table above retains the original assessment. UI08 and SYS07 continue to exclude changes to client protections and forced extra launches.

The following extend the comparison. Retain all existing [tool contracts](TOOLS.md) and offline workflows including archive import, privacy filtering, hybrid search, OCR, local transcription, reports, timelines, dossiers, open loops and triggers. Keep Windows read support independent of macOS. The [acceptance plan](ACCEPTANCE.md) tracks the requirements that cut across features.

## MCP implementation cross-reference

The left column uses public vocabulary and static names from the [2.18 release](https://github.com/X1a0He/X1a0HeWeixinPlugin/releases/tag/2.18.0). Some names describe permissions or internal routing groups. The index makes no claim about which names are externally callable. The right column uses our own public API, with the `wechat_core_` prefix omitted. The baseline columns above stay frozen. The [social workspace](SOCIAL.md) implements scoped reads and private rehearsal records. The [desktop guide](DESKTOP.md) covers the optional local views and the [25 acceptance cases](ACCEPTANCE.md#p6--desktop-workspace). Native W and C capabilities remain open even when an offline check passes.

| Reference feature or observed label | Matrix | Current implementation and gap |
| --- | --- | --- |
| `system.status`, `instances.list`, `accounts.list` | SYS03–06 | `health`, `stats` for the selected profile. No live roster |
| `operations.get` | SYS08 | `operation_get`, `reconcile`, `queue_control`. Lookup requires the caller key. Upstream IDs serve as evidence only |
| `events.read` | SYS09 | `events`, `refresh`, `sync_history` and scoped resources. No multi-instance event broker |
| `jobs.get`, `jobs.cancel` | SYS10 | [Profile jobs](MEDIA_JOBS.md) persist progress, deadlines, cancellation and item receipts. Native `media_operation` remains unavailable |
| `conversations.read`, `conversations.mark_read` | READ01–02, MSG09 | `sessions`, `resolve_session`, `unread`. No mark-read action |
| `messages.query`, `messages.read`, `messages.count` | READ03, READ08 | `messages`, `context`, `timeline` with local counts. `import_zip` and `imported_search` cover a separate archive source |
| `messages.search`, `search.global` | READ04–06 | `search`, `search_all`, `dossier` and local index. `wechat_media_search` scopes chat text, attachment names and attributed favorites to one login. `wechat_social_search` adds typed people, groups and supported account categories. Service-account shards (`biz_message_*.db`), including template cards and article pushes, are included by default; `CHATVAULT_INCLUDE_BIZ_MESSAGES=0` excludes them |
| `messages.export`, `messages.export_media` | READ07 | Private TXT, JSONL and Markdown jobs with optional cached media, plus existing CLI exports and `media_export` |
| `messages.send_text`, `messages.reply` | MSG01–04 | `send_text` via configured adapter. `reply_quote` unavailable. No native mention guarantee |
| `messages.send_image`, `messages.send_video`, `messages.send_file` | MSG03, MSG05–06 | No native attachment transport |
| `messages.send_sticker`, `messages.send_contact_card`, `messages.send_note` | MSG07–08, NOTE05 | Synthetic sticker, card and one-friend note sharing. No native submission |
| `messages.revoke`, `messages.favorite`, `groups.pin_message` | MSG10–12 | `recalls` and `recall_stats` are local records. Rehearse recall, favorites and exact group pins on fixtures only |
| `messages.read_media`, `messages.read_file` | MED01–05 | Local `media_status`, `media_inbox`, `media_retention`, `image_derive`, `media_export` plus private media jobs. Acquisition and rules have synthetic evidence only. Native `download_original` unavailable |
| `messages.download_voice_wav`, `messages.get_voice_transcript` | MED06–07 | `audio_derive` and verified local WAV jobs. Synthetic transcript origins are separate from local transcription |
| `stickers.list`, `stickers.export`, `stickers.exportAll` | MED08–09 | [Visible sticker messages](MEDIA_JOBS.md#sticker-messages-and-shared-notes), GIF previews and per-item exports. The saved catalog remains synthetic |
| `messages.read_note_document`, `notes.read_media` | MED10–11 | [Local shared notes](MEDIA_JOBS.md#sticker-messages-and-shared-notes) with revision-bound slots and verified cached bytes. Acquisition rules remain synthetic |
| `contacts.read`, `contacts.get`, `tags.list`, `tags.members` | PPL01–03 | `contacts`, `dossier` plus typed directory, picker, optional profile fields and scoped label counts |
| `tags.create`, `tags.rename`, `tags.delete`, `tags.add_members`, `tags.remove_members` | PPL04–05 | Synthetic label CRUD and batches of up to 100 visible identities with individual outcomes |
| `contacts.set_remark`, `contacts.get_permissions`, `contacts.set_permissions` | PPL06–07 | Scoped fields where supplied. Rehearse one change per revision on a demo |
| `contacts.set_starred`, `contacts.set_blocked`, `contacts.delete` | PPL08, PPL11 | Synthetic star and block switches. Removing a friend requires explicit history retention and readback |
| `friend_requests.list`, `friend_requests.accept`, `contacts.add`, `contacts.add_from_group` | PPL09–10 | Fixture inbox, expiry, reviewed greetings, exact group checks and duplicate protection. No client requests |
| `groups.members`, group settings and `groups.leave` | GRP01–09 | Shared groups and roster reads. Synthetic membership, rename, notice, preferences, inert QR sample and non-owner exit. The desktop compares complete adjacent rosters and shows current role badges |
| `moments.query`, `moments.get`, `moments.read_media`, `moments.export` | MOM01–03 | `moments`, `moments_search`, `moments_image_export`, `moments_cache_export` and scoped post details, verified local ranges and a private ZIP with a manifest |
| `moments.like`, `moments.comment`, `moments.publish`, `moments.delete` | MOM04–07 | Private rehearsal of likes, comment ancestry, selected audiences, media, mentions and owned deletion |
| `notes.get`, `notes.create`, `notes.update`, `notes.delete` | NOTE01–04 | Scoped favorites, revision-bound notes and ordered attachments. Synthetic create, edit and delete with independent readback |
| Message repeat and voice forwarding | MSG13 | Preserve representation in local rehearsal receipts. No client action |
| Reply rules, schedules and history | AUTO01–08 | Reviewed local bindings, tests, ordered effects and decision filters. No listener or transport |
| Local recall evidence and alerts | REC01–06 | Authorized observations, masks, typed forwarding rehearsal and deletion. No recall interception |
| Packet and transfer activity | PAY01–03 | Local outcome evidence, quiet periods and private totals. No payment, claim or external notification |
| Appearance, navigation, content filters and links | UI01–04, UI06 | Independent macOS interface, verified synthetic players and offline readers. Manual browser handoff. No client modification |
