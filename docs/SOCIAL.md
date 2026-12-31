# Contacts, groups, Moments and notes

Use one [connection profile](COMPANION.md) to search a directory, inspect a group, read a timeline or note, and export a private Moments ZIP. Each call selects one instance and login generation. Registered profiles only read an explicitly bound copy. A synthetic demo rehearses changes locally by default. An explicitly configured [Moments command adapter](#dispatch-through-a-local-moments-helper) can dispatch approved actions to an external WeChat UI helper.

## Try the demo

From a checkout with the Python package installed and the macOS Swift toolchain available, create a fresh private demo. The helper reads the registration through inherited pipes. The last command only prints a client entry.

```sh
work="$(mktemp -d)"
profile="$work/social"
swift build --package-path companion --scratch-path "$work/build" -c release
helper="$(swift build --package-path companion --scratch-path "$work/build" -c release --show-bin-path)/wechat-companion"
chatvault-mcp companion init-demo --with-social --name alpha --profile "$profile"
chatvault-mcp companion client-config --profile "$profile" --companion "$helper" --social-tools
```

The demo starts with two contacts named Alice. Open the picker and compare IDs. Enter `/alice` to search, `p` for people, `g` for groups, `a` for all sections, `n` or `b` to page and `q` to cancel. A number selects the corresponding row only after a fresh check. Set `--language zh` for Chinese. The picker writes its interface to stderr and a single result to stdout.

```sh
chatvault-mcp companion social pick --profile "$profile" --companion "$helper" \
  --instance demo-alpha --generation 1 --language en --limit 5
```

Other owner commands read one JSON argument object from stdin, with a 64 KiB limit. Use the tool suffix as the operation. The CLI has `save` in place of the two in-memory archive tools.

```sh
social_demo() {
  chatvault-mcp companion social --profile "$profile" --companion "$helper" "$@"
}
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"query":"Alice"}' | social_demo search
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"note_id":"9003","check_media":true}' | social_demo note
printf '%s\n' '{"selection":{"login":{"instance":"demo-alpha","generation":1},"limit":2,"include_media":true}}' | social_demo save
```

The one-time demo registration ages out after one hour. Use a new private directory when starting another exercise. Neither the demo nor the client entry changes installed MCP settings.

## Choose the surface

Use `--connection-profile` and `--companion` on `chatvault-mcp mcp`, or `--profile` and `--companion` on `companion client-config`. The following options are stdio-only. The default connection profile keeps its nine tools. The standard 50-tool server and its 40-tool core are unchanged.

| Choice | Added tools | Effect |
| --- | --- | --- |
| `--social-tools` on a registered profile | 12 | Read an authorized local snapshot and build a private in-memory archive |
| `--social-tools` on a demo created with `--with-social` | 15 | Also read incoming fixture requests, an inert QR sample and asset IDs |
| `--social-sandbox` on that demo | 18 | Include the reads and three tools for confirmation, rehearsal and receipts |
| `--social-sandbox --media-tools --action-sandbox` | 35 | A total of 44 tools when all three workspaces were initialized |

Use a different process and profile for each account. Start with `wechat_core_instances` and use the selected `instance` and `generation` in `login`. The profile policy, current registration and privacy settings restrict every read, including nested identities. The scope is at most 128 explicitly permitted conversation IDs. Include permitted person IDs as well as group IDs to see those members. Shared groups also need the account's own ID on the permitted roster. A directory search never implicitly chooses one of several matches.

All calls require `read`. The companion itself issues no native write route. Reading bytes, checking media, requesting a QR sample or using synthetic assets requires `media`. The demo initializer grants `write` for local rehearsals. A current write grant and the separate sandbox flag are required for preview, simulation and explicit receipt reconciliation. An owner can save a readable snapshot without a demo write grant. Any policy revision invalidates old confirmations and receipt access under the new scope.

## Tool reference

The caller provides a `login` object with `instance` and `generation` unless the tool accepts a nested `selection` or `request`. IDs are strings. Offsets and slot indexes start at zero. List pages contain at most 100 rows. `count_scope=visible` means counts cover visible matches only. `roster_resolved` describes whether the source roster could be resolved, independently of privacy filtering. Timestamps are Unix seconds, including both endpoints.

| Tool | Other arguments and result |
| --- | --- |
| `wechat_social_search` | Optional `query`, `kind`, `tag_id`, `friends_only`, `offset` and `limit`. Section counts span the matching kinds. Results distinguish `person`, `group`, `official`, `service` and `unknown` |
| `wechat_social_profile` | `contact_id` and optional `fields` from `alias`, `remark`, `region`, `gender`, `labels`, `phone`, `email`, `permissions`, `starred` and `blocked`. Missing fields stay absent |
| `wechat_social_tags` | Optional `tag_id`, `offset` and `limit`. Without an ID, return labels and distinct visible counts. With an ID, return visible members |
| `wechat_social_group` | `group_id` and optional `query`, `offset`, `limit`. Check `roster_resolved` and the individual roles before interpreting the roster |
| `wechat_social_shared` | `contact_id` and optional `offset`, `limit`. Includes non-friends when both memberships are visible |
| `wechat_social_timeline` | Optional `author`, `since`, `until`, `offset`, `limit`. Shows the account tag, observation time, age and gaps. Select an author for an album |
| `wechat_social_post` | `post_id` and optional `include_location`, `check_media`. Unobserved likes and comments remain null. `audience_observed=false` means the local copy cannot establish who was allowed to see a post. Hidden parents suppress their replies |
| `wechat_social_favorites` | Optional `kind`, `query`, `label`, `offset`, `limit` combined as filters |
| `wechat_social_note` | `note_id` and optional `check_media`. Retains the original order, including unavailable attachment slots |
| `wechat_social_attachment` | `source` of `post` or `note`, `source_id`, `revision`, `index` and optional offset and byte limit. Returns the variant and full digest with the requested bytes |
| `wechat_social_archive` | `selection` containing `login` and optional `author`, `since`, `until`, `limit` (1–500), `include_media` and `include_location`. Returns a private handle |
| `wechat_social_archive_read` | `handle` and optional `offset` and `limit`. Read base64 chunks of up to 256 KiB and follow `next_offset` until null |
| `wechat_social_requests` | Demo only. Optional `offset` and `limit`. Incoming IDs, subjects, revisions and expiry |
| `wechat_social_group_code` | Demo only. `group_id` of `demo_team@chatroom`. A five-minute sample PNG encodes `offline:demo_team` and has `joinable=false` |
| `wechat_social_assets` | Demo only. Inspect fixture IDs `photo`, `photo-2` through `photo-9`, `video` and `file`. The API accepts no filesystem path |
| `wechat_social_preview` | Sandbox only. `request` with `login`, `idempotency_key` and `change`. Returns a bound preview, confirmation value and expiry |
| `wechat_social_simulate` | Sandbox only. The original `request` and an explicit `approval` for that preview. The command adapter can also dispatch a real Moments action |
| `wechat_social_operation_get` | Sandbox only. `idempotency_key` and optional `reconcile`. Checks existing evidence without repeating an operation |

A result uses `wechat.social.v1` and identifies `source` as `local_snapshot` or `synthetic`. For reads and rehearsals, `native_verified`, `external_dispatch`, `network_used` and `live` stay false. `delivery` remains `not_applicable`, including for simulated cards, invitations and shares. An unsupported or revoked request returns an availability code or a CLI error. No automatic fallback selects another profile.

## Review an example

Use a fresh demo and the shell function above. The following request changes one synthetic star. Review the actor, contact ID, change, affected identities, destination and any history choice.

```sh
request='{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"star-1","change":{"kind":"contact_setting","subject":"wxid_alice","revision":1,"setting":"starred","enabled":true}}'
printf '{"request":%s}\n' "$request" | social_demo preview --sandbox
```

Only after reviewing the exact result, copy `preview.confirm` into `approval` and add `approved=true` and the top-level `confirmation` string. In this example the defaults for the other approval fields already match. Replace the placeholder with the reviewed value. The confirmation expires in 120 seconds. A receipt lookup then reports `expired` for an unused preview. Start a new review with a new key only if the change is still intended.

```sh
printf '{"request":%s,"approval":{"approved":true,"subject":"wxid_alice","confirmation":"REVIEWED_VALUE"}}\n' "$request" | social_demo simulate --sandbox
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"star-1","reconcile":true}' | social_demo operation_get --sandbox
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"contact_id":"wxid_alice","fields":["starred"]}' | social_demo profile
```

A successful rehearsal returns `simulated` and `fixture_verified=true`. The contact now has `revision=2` and `starred=true`. The caller supplies the approval, so it proves matching inputs only. It cannot establish human consent for a real action.

## Rehearse a Moments interaction

Use a fresh `--with-social` demo. The CLI requires `--sandbox` for each action. For MCP, start the same demo with `--social-sandbox` and pass the same JSON objects to `wechat_social_post`, `wechat_social_preview`, `wechat_social_simulate` and `wechat_social_operation_get`. Registered profiles remain read-only.

Set `request.moments_adapter` to `"synthetic"` for a readable action summary and a verified `interaction` receipt. This adapter changes only the demo fixture. Omitting the field keeps the original social rehearsal and receipt format. The only other adapter is `command`. Both adapters are limited to `post_like`, `post_comment` and `post_publish`. Use only synthetic text.

First read the exact post. In a fresh demo, post `8001` has revision 1 and a visible comment `comment-one` by `wxid_bob`.

```sh
post='{"login":{"instance":"demo-alpha","generation":1},"post_id":"8001"}'
printf '%s\n' "$post" | social_demo post
request='{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"like-1","moments_adapter":"synthetic","change":{"kind":"post_like","subject":"8001","revision":1,"enabled":true}}'
printf '{"request":%s}\n' "$request" | social_demo preview --sandbox
```

Review `preview.details.summary`, the post text and author, the exact change and `preview.details.expected`. Preview leaves the post untouched. To approve within 120 seconds, copy `preview.confirm` and add `approved=true` and the returned `confirmation`. Keep the original request unchanged.

```sh
printf '{"request":%s,"approval":{"approved":true,"subject":"8001","confirmation":"REVIEWED_VALUE"}}\n' "$request" | social_demo simulate --sandbox
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"like-1","reconcile":true}' | social_demo operation_get --sandbox
printf '%s\n' "$post" | social_demo post
```

With `state=simulated` and `fixture_verified=true`, the receipt for this example includes the following object.

```json
{"interaction":{"adapter":"synthetic","action":"like","post_id":"8001","revision":2,"liked":true}}
```

For each subsequent action, read the current revision and choose a fresh key for the new intent. These examples assume each preceding change was verified in order.

| Action | `request.change` |
| --- | --- |
| Unlike | `{"kind":"post_like","subject":"8001","revision":2,"enabled":false}` |
| Comment | `{"kind":"post_comment","subject":"8001","revision":3,"text":"Sample"}` |
| Reply | `{"kind":"post_comment","subject":"8001","revision":4,"parent":"comment-one","text":"Ready"}` |

For a reply, check `preview.details.reply_to` and keep the exact parent author's ID in `approval.destination`. A parent must be visible on that same post, including its ancestry. A stale revision, missing post, unobserved interaction list, ambiguous actor like or unchanged like state stops the action. The fixture is checked again under the writer lock.

Readback checks the full post and the visible actor's effect. For comments and replies, `interaction.comment_id` equals `result_id` and `interaction.parent` is null or the reviewed parent ID. The receipt omits the body. A verified receipt records the result at verification time. Use `post` for current state. For `unknown`, reconcile the original key as described under [Recovery](#recovery). No verified `interaction` is returned until the evidence matches. Both `native_verified` and `external_dispatch` remain false.

## Rehearse a Moments post

Use the same demo, `social_demo` function and sandbox flags as above. For MCP use `wechat_social_preview`, `wechat_social_simulate`, `wechat_social_operation_get` and `wechat_social_post`. Set `moments_adapter` to `"synthetic"` for a publication summary and a verified `publication` receipt. Omitting it keeps the existing `post_publish` rehearsal format.

Start with synthetic text and an explicit audience. This example targets one demo friend.

```sh
request='{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"publish-1","moments_adapter":"synthetic","change":{"kind":"post_publish","text":"Demo post","audience":"selected","people":["wxid_alice"]}}'
printf '{"request":%s}\n' "$request" | social_demo preview --sandbox
```

Check `preview.login`, the author and account tag in `preview.details`, the exact `post_text`, `audience`, recipients, mentions and any assets. Compare the account tag with `timeline.account`. The post ID in `preview.confirm.subject` is only a proposal. The timeline has not changed.

- `self` means only the author. An empty `affected` list here is intentional.
- `friends` requires a resolvable fixture directory and known eligibility. `selected` requires exact people or labels. Review every ID in `preview.confirm.affected`.
- Missing or unknown audience values are invalid. A read with `audience_observed=false` means visibility is unknown. Never infer a private or friends audience from it. A publish preview requires a known audience, and the writer rechecks identities and visibility before applying it.
- Optionally add `"assets":["photo","photo-2"]` to the change before preview. The adapter accepts up to nine distinct demo image IDs. It rejects videos, files and paths.

Only after review, copy the **entire** `preview.confirm` object into `approval`, then add `approved=true` and the returned `confirmation`. Replace both placeholders below. Keep the request unchanged and approve within 120 seconds.

```sh
printf '{"request":%s,"approval":{"approved":true,"subject":"PROPOSED_POST_ID","affected":["wxid_alice"],"destination":null,"retain_history":false,"confirmation":"REVIEWED_VALUE"}}\n' "$request" | social_demo simulate --sandbox
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"publish-1","reconcile":true}' | social_demo operation_get --sandbox
```

With `state=simulated` and `fixture_verified=true`, `publication` matches `preview.details.expected`. It reports the adapter, action, post ID, revision, audience and recipient and media counts. Use the returned `result_id` for current content.

```sh
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"post_id":"RESULT_ID"}' | social_demo post
```

Verification checks the stored post, watched identities, labels, asset bytes and the visible audience. If evidence is missing or differs, the operation stays `unknown` without a verified publication. Reconcile the same key as described under [Recovery](#recovery). Replaying the original approval cannot create a second post. Both `external_dispatch` and `native_verified` stay false.

## Dispatch through a local Moments helper

**With `moments_adapter="command"`, an approved `simulate` can change WeChat.** The same demo profile, sandbox flags, write grant, exact login, scoped preview and 120-second confirmation window apply. Registered profiles remain read-only. The caller supplies the approval, so only enable the helper for trusted clients with a human review step. An optional macOS [example UI helper](CONFIG.md#example-macos-ui-helper) ships in `scripts/wechat_ui_helper.swift`; it currently implements `publish`, while likes, comments and replies require your own helper.

Set the environment on the CLI or stdio server process. Use a trusted executable and absolute paths for any script arguments. For example, preview a like with a fresh key.

```sh
export CHATVAULT_MOMENTS_ADAPTER_CMD='"/opt/local/Moments Helper" --stdio'
request='{"login":{"instance":"demo-alpha","generation":1},"idempotency_key":"external-1","moments_adapter":"command","change":{"kind":"post_like","subject":"8001","revision":1,"enabled":true}}'
printf '{"request":%s}\n' "$request" | social_demo preview --sandbox
```

Preview parses the command with `shlex.split`, resolves the executable and binds a fingerprint of the argument list to the review. It never runs the helper or changes the fixture. Missing or blank settings return `moments_adapter_command_missing`. Bad quoting, an empty executable or an unresolved program returns `moments_adapter_command_invalid`. A changed command invalidates the preview. Omitting the adapter or choosing `synthetic` never invokes the helper, even when configured.

Review the actor, account tag, target, change and audience. Only after approval, pass the original request and matching approval to `simulate` as above. The winning worker starts one process without a shell. It sends one UTF-8 JSON object followed by a newline on stdin and closes the pipe. This example shows the helper input for a like.

```json
{"operation_id":"soc-0123456789abcdef0123456789abcdef","action":"like","actor":"wxid_demo","account":"0123456789abcdef","author":"wxid_alice","target":"8001","post_id":"8001","revision":1,"enabled":true}
```

| Action | Payload details |
| --- | --- |
| `like`, `unlike` | `enabled` is the desired state. `target` and `post_id` identify the reviewed post. `revision` is its **input** revision |
| `comment`, `reply` | Same post fields plus `text`, proposed `comment_id` equal to `new_id`, and `parent` and `destination` for the parent comment ID and its author. Both are null for a top-level comment |
| `publish` | `author` equals `actor`. `target`, `post_id` and `new_id` are the proposed post ID, with revision 1. Includes `text`, `audience`, expanded `recipients`, `people`, `labels`, `mentions`, ordered image IDs in `assets` and matching metadata including SHA-256 in `media` |

The macOS helper must have any required Accessibility permissions. Bind the fixture's account tag and IDs to independently validated UI identities. Check the logged-in account, post, revision, parent, desired like state, exact audience and any mapped image bytes before acting. Stop on ambiguity or drift. Demo IDs and revisions have no automatic native mapping. Deduplicate by `operation_id`, perform the action once and only report native verification after observing the effect in WeChat. Avoid logging content or invoking ChatVault from the helper while the fixture writer lock is held.

Exit zero and write exactly one UTF-8 JSON object (up to 64 KiB) to stdout. This reply acknowledges dispatch without native verification.

```json
{"ok":true,"native_verified":false}
```

Only boolean `ok=true` acknowledges dispatch. Optional `native_verified` must be boolean and defaults to false. An echoed `operation_id` must match. Stderr is discarded.

- After acknowledgement, ChatVault commits the projected change and checks it through the scoped fixture reader. A successful receipt has `state=dispatched`, `adapter=command`, `external_dispatch=true` and `fixture_verified=true`. The verified `interaction` or `publication` uses fixture IDs and the resulting revision. Only an explicit helper `true` sets `native_verified=true`. The envelope's source, live and network fields describe the local reader. No recipient delivery is inferred.
- A timeout (30 seconds), crash, nonzero exit, missing acknowledgement or malformed reply leaves `state=unknown`, `external_dispatch=null` and `native_verified=false`. A lost or mismatched fixture readback also withholds success. Check the UI and reconcile the original key. Reconciliation can verify committed evidence but never starts the helper. An unchanged fixture cannot rule out a UI action, even after expiry. Never force a retry with a fresh key.

## Change kinds

Every existing object requires its exact `subject` ID and positive `revision`. Read both from the current view. New tags, notes and posts get a proposed ID at preview time. Set `change.kind` to one value below. Extra fields, duplicate selections and substitutions are refused.

| Kind | Additional fields and conditions |
| --- | --- |
| `contact_card` | `destination` must be a different friend or a joined group. Confirm the contact and destination independently |
| `contact_remark` | `text` sets a remark. An empty string clears it |
| `contact_setting` | `setting` of `chat_only`, `hide_my_moments`, `hide_their_moments`, `starred` or `blocked`, and boolean `enabled` |
| `friend_accept` | `request_id` and `request_revision` for an unexpired request belonging to the exact person |
| `friend_request` | `greeting` and optional `group` with verified shared membership. Stores a synthetic submission only |
| `friend_delete` | `retain_history=true`. Confirm affected labels and retention. Up to 1,024 generated label IDs fit the confirmation. A larger set stops before preview. The receipt includes a separate history check |
| `tag_create` | `name` for a new unique label |
| `tag_rename` | `name` distinct after normalization |
| `tag_delete` | Confirm the current member IDs |
| `tag_add` | `members` with 1–100 distinct IDs. Inspect individual results |
| `tag_remove` | `members` with 1–100 distinct IDs. A non-member stays unchanged |
| `group_pin` | `message_id` as an exact decimal string in the selected room |
| `group_unpin` | `message_id` must identify a currently pinned message |
| `group_invite` | `members` with 1–100 IDs. Invitations remain pending without granting membership |
| `group_remove` | `members` with 1–100 IDs. Owners, self and unresolved roles are protected |
| `group_rename` | `name` changes both the group and directory entry |
| `group_announcement` | `text` replaces only a known plain announcement |
| `group_nickname` | `text` updates the actor’s group nickname |
| `group_setting` | `setting` of `approval`, `muted`, `save_to_contacts` or `show_names`, and boolean `enabled` |
| `group_leave` | `retain_history=true`. The actor must be a non-owner with verified membership |
| `post_like` | Boolean `enabled`. Requires observed likes |
| `post_comment` | `text` and optional visible `parent` comment ID. The reply retains the parent’s author |
| `post_publish` | `text` or `assets`, `audience` and optional `people`, `labels`, `mentions`. See audience rules below |
| `post_delete` | Only an owned post at the selected revision |
| `note_create` | `title`, `text` and optional ordered `assets` |
| `note_edit` | `title` and `text`. Recheck every slot, including missing ones, and preserve all attachments |
| `note_delete` | Confirm the current owned revision and check absence |
| `note_share` | A single `destination` friend. A group or multiple recipients are refused |

Creating or renaming a label requires a complete view of label names to check uniqueness. When a name is hidden, even indirectly because every member is excluded, both operations return `tag_unavailable` for all candidates. Membership changes still work on a fully visible label.

Group management requires a verified owner or administrator. Personal preferences and leaving have separate rules. A fresh role check occurs when the change is applied. Membership and label batches report one outcome per selected identity. A mixed result is `partial`. If every entry is skipped the result is `rejected`, with no change to the fixture.

For a post choose `self`, `friends` or `selected`. Only `selected` accepts `people` or `labels`, and at least one is required. The preview expands the union to visible, eligible friends. The actor is never an eligible friend. Use `self` for a private post. An incomplete label, unknown permission, missing recipient or changed selection prevents the operation. Mentions must be inside that exact audience. Supply up to nine distinct image IDs. The original rehearsal without `moments_adapter` also accepts a single video ID. The bundled demo provides nine generated images so the full selection and ordering can be rehearsed. Rehearsals never upload media.

## Snapshot coverage and export

A registered copy can supply typed contacts and optional profile columns, group roles, attributed favorites and a local `SnsTimeLine`. The reader never guesses special account types from an ID prefix. A contact without reliable type information can appear as `unknown`. Revisions on registered copies are comparison fingerprints. They do not imply an upstream edit counter.

Optional normalized metadata can include `likes/like` with `author` and `comments/comment` with `id`, `author` and optional `replyTo`. Unsupported or ambiguous interaction data stays unobserved. A malformed field can produce `incomplete_timeline` without dropping an attributable post. The observation time for a registered timeline estimates the last local database or WAL write. `complete=false` means the local copy cannot establish remote coverage.

A registered attachment needs a supplied SHA-256, expected size and matching owner-only bytes under `snapshot/social-media/<sha256>`. The snapshot publisher supplies that optional directory. The reader never substitutes files from the chat media directory. A declared variant describes that snapshot. File, image and video validation can reject unsupported formats. The reader never follows a remote URL or promotes a thumbnail to an original.

The ZIP includes `manifest.json` and only requested, verified local media. Location is omitted by default. The receipt reports `has_more` for a limited selection, `missing` for requested files and `gaps` for snapshot limitations. Missing media or incomplete timeline metadata produces `partial`. The archive limit is 128 MiB. An unavailable timeline produces no archive. Each server holds at most one active archive handle for 120 seconds. A new export replaces it. Scope changes invalidate access. The CLI saves an owner-only ZIP under `social-exports/` in the selected profile. No stdio tool accepts a destination path.

## Recovery

Use the original profile, login and key. A different request with the same key conflicts. A repeated simulation returns the recorded outcome. Reconciliation can verify committed changes after a lost reply. If the evidence is absent or different, keep the result in `unknown` and never issue a new key to force a retry. An uncertain friendship request also blocks a second key for the same person.

A worker that encounters a known precondition failure rolls back its own transaction. After a crash, rollback proof applies only to fixture-only reservations. Explicit reconciliation requires an expired reservation and no outcome. It checks the original fixture revision and content digest. For a pending friendship request it can also account for every intervening revision through separately verified operations, excluding any other request for the same person. A missing link leaves the request in `unknown`.

With proof, reconciliation closes the old key as `rejected` with `rollback_verified=true` under the writer lock. A late worker cannot then apply it. A new change requires a fresh review. Nothing retries automatically. This rule cannot resolve any external send.

See the [acceptance table](ACCEPTANCE.md#p5--social-workspace) and [recovery tests](../tests/social/test_recovery.py) for the limits of these claims.
