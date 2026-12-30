# Private desktop workspace

Use the independent macOS window to edit reply rules, test a message, compare group rosters and review local alerts. Each workspace belongs to one explicitly registered instance and login generation. **Nothing connects to the desktop chat client, sends a message, collects money or publishes a notification.** No credentials, client installation or listening service are needed.

## Try the demo

For a disposable app with its own runtime and sample workspaces, [build and check ChatVault Demo](../desktop/README.md). The steps below build the individual programs for development.

Use a source checkout or source archive with the Python package installed, macOS 13 or later and a Swift toolchain with the macOS SDK. The wheel supplies the Python backend and silent sample. Build the two dependency-free Swift executables separately. Keep both in an owner-controlled directory. All examples below use the same shell.

```sh
work="$(mktemp -d "${TMPDIR:-/tmp}/wechat-desk.XXXXXXXX")"
profile="$work/alpha"
other="$work/bravo"
swift build --package-path companion --scratch-path "$work/helper" -c release
helper="$(swift build --package-path companion --scratch-path "$work/helper" -c release --show-bin-path)/wechat-companion"
swift build --package-path desktop --scratch-path "$work/app" -c release
desk="$(swift build --package-path desktop --scratch-path "$work/app" -c release --show-bin-path)/wechat-desk"
chatvault-mcp companion init-demo --with-desktop --name alpha --profile "$profile"
chatvault-mcp companion init-demo --with-desktop --name bravo --profile "$other"
```

The demo has synthetic contacts, group roles, a local timeline, three **disabled** rules and a private database. Load observations into the first profile only. Repeating this command will not create duplicate observations.

```sh
desktop_demo() {
  chatvault-mcp companion desk --profile "$profile" --companion "$helper" "$1"
}
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1}}' | desktop_demo examples
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1}}' | desktop_demo status
chatvault-mcp companion client-config --profile "$profile" --companion "$helper" --desktop-tools
```

The last command prints a client entry. It leaves existing client settings untouched. Start the window interactively with `chatvault-mcp companion desktop --profile "$profile" --profile "$other" --companion "$helper" --app "$desk"`. Closing the main window ends this local session. One profile opens directly. Two to eight profiles require a choice. Compare the instance, account tag and generation even if the names look identical. This selector never starts a second desktop chat client.

1. Choose **demo-alpha**. A dismissible **Demo guide** opens above the workspace: step 1 states the local-only, no-send scope; step 2 opens **Messages** to inspect a sample chat; step 3 opens **Reply rules** with a sample message filled in for **Test rule**. Reopen the guide from the sparkle button in the toolbar. It resets when the workspace is locked or changed, is never saved, and never appears for registered workspaces. Then select **Reply rules → Launch checklist**. Enter `checklist` for the sample group. **Test rule** previews the selected rule while it is off and leaves the cursor unchanged.
2. Select **Enable**. Inspect the audience and the file attachment before confirming. Enter the sample again. **Rehearse** uses active rules in priority order and records one synthetic observation. Advance the text and file separately in the receipt. Return through **Decisions → Receipts** after a restart.
3. Inspect **Recalls**, **Payments** and **Alerts**. A red packet arrival has an unknown outcome. Only the documented transfer contributes to the amount. **Reveal amounts** applies to the current owner view. Lock, change pages or switch accounts to conceal it again.
4. Choose **Groups → Compare roster** to establish a baseline. Repeat after a membership change in the [social demo](SOCIAL.md). Incomplete observations interrupt the comparison. A departure links to the still-visible local profile.
5. In **Settings**, preview language, theme, title and badge changes. Save with **Review changes → Confirm**. Reset restores appearance and discovery preferences independently of the rule book.

6. Open **About and maintenance** from the app menu or the information button. Review **Startup checks** and the selected workspace before changing anything. **Cache cleanup** covers only the two project-generated caches. [Check eligibility and consequences](MAINTENANCE.md#review-cleanup) before confirming.

The desktop reads local release metadata by default. An optional public version check needs `--allow-update-check` when launching and an explicit click in the window. The Python parent enforces the update policy. The command cannot be combined with `--verify-ui`.

The window defaults to Chinese for the China region and English elsewhere. Choose either language explicitly. **⌘1** through **⌘9** select the nine main sections, **⌘,** opens Settings, **⌘0** changes workspace, **⌘R** refreshes and **⇧⌘L** locks. Escape closes a dialog. The menu bar title is visible outside the main window while active. Use a non-sensitive title and prefix. Locking, minimizing or leaving the app clears the content and restores a neutral title. Rechecking access validates the local grant. The operating system remains responsible for user authentication.

## Rule behavior

- The first enabled match with an enabled candidate wins. Use the arrows to set the execution order. A binding selects DMs, groups or both. An empty target list covers eligible chats of that class. Account exclusions, disabled chat overrides and self or automated origins take precedence.
- Text, direct mentions, group-wide mentions and taps may describe one event. Give the complete trigger set on the first observation. Extra callbacks for the same occurrence cannot trigger another reply. Changed content under the same identity fails.
- Choose any input, exact text, containment, prefix or a bounded regular expression. Combine up to 12 terms with any or all. Excluded terms win. Literal matching uses Unicode normalization, optional case folding and preserved, collapsed or removed whitespace. Each regex set runs in an isolated interpreter with a one-second timeout.
- Share links the same rule. A clone is independent. Both start disabled. Splitting moves a strict subset of an explicit target list into an independent rule without changing its active state. Undo restores the most recent removal. Sequential choices remember the previous candidate per chat and shared recipe. Random choices and delays are stable for the same event and scope.
- Each candidate contains one to eight ordered parts. Text accepts `{peer}`, `{sender}`, `{kind}` and `{text}`. Echoing input into a stored part requires a retained source. Synthetic attachment IDs include `photo`, `photo-2` through `photo-9`, `voice`, `video` and `file`. A missing or changed attachment stops processing.
- Use an IANA time zone. Weekdays run from Monday 0 to Sunday 6. A daily window includes the starting minute and excludes the ending minute. After midnight it belongs to the previous start day. Rule hours narrow account hours. The event must qualify at occurrence, intake, scheduled time and execution. An out-of-window event is skipped permanently. A lower-priority rule cannot override that decision.
- Delay and minimum interval use a chat override first, followed by rule and account defaults. Delay may be immediate, fixed or random within an inclusive range. The minimum interval separates planned times for the same target. A future time never starts a background worker. Advance the rehearsal manually when it becomes due.

## Owner commands

`companion desk` reads one strict JSON object of up to 64 KiB from stdin. Include `login` from initialization in every request. Private responses can contain text or approval values. Keep them local. The [owner command registry](../src/chatvault_mcp/desk/api.py) includes the eight reads below and the following local operations.

| Operation | Arguments and result |
| --- | --- |
| `settings`, `dashboard` | Inspect the revision and current settings. The dashboard adds owner-only lists, masked payments and recent receipts |
| `try_rule` | Pass a saved `row` ID and a typed `message` to test just that rule, including a disabled rule. The owner sees candidate text, with no change to settings or cursors |
| `profile` | Pass `contact_id` for one currently visible identity |
| `observe` | Supply one `observation` with a stable `event_id`, integer Unix `occurred` time, exact `peer` and `sender`. Use `event` of `message`, `recall`, `missing`, `arrival` or `outcome` |
| `refresh` | Pass a group `peer` to compare its roster with the last complete baseline |
| `review` | Supply `intent` with a new `key`, current `revision` and typed `change`. Check the plan, people, affected operations and deletion count |
| `confirm` | Pass the same `intent` plus `approval` with `approved` true and the exact `confirmation` from that preview within 120 seconds. A repeat returns the original local result |
| `advance`, `get` | Pass `operation_id`. Advance one part by default, up to eight. Use `get` with `reconcile` true to inspect existing evidence for an uncertain part |
| `reveal` | Explicitly read documented amounts and sums by currency. Optional `peer`, `offset` and `limit` |
| `visit` | Supply `url` and `kind` to increment a local domain counter. Does not open the link |
| `examples`, `video` | Synthetic profiles only. Load the demo observations, or read the authorized silent sample for an exact `record` in `area` of `chat` or `moments` |

The [change schema](../src/chatvault_mcp/desk/changes.py) accepts these discriminators in `change.kind`.

- Rule changes use `create`, `edit`, `assign`, `share`, `clone`, `split`, `enable`, `reorder`, `remove` and `undo`.
- `settings` replaces the supplied sections. Start with the current section to preserve other values. `reset_appearance` restores appearance defaults. `hide` and `unhide` control a recall record. `clear` requires a collection of `decisions`, `recalls`, `payments` or `departures`. The default is the current grant. Select a chat or one eligible archive or payment record, or explicitly request `all_epochs` across this profile's earlier grants.
- `repeat`, `forward_voice`, `forward_recall` and `forward_payment` require an exact source, destination, record and representation. They produce synthetic rehearsal records only. A repeat stays in the source chat. Voice remains voice. A payment reminder uses `payment_notice` and contains no amount.

For example, request a preview on a fresh demo. Keep the result private. The command below does not enable a rule.

```sh
umask 077
printf '%s\n' '{"login":{"instance":"demo-alpha","generation":1},"intent":{"revision":1,"key":"inspect-launch","change":{"kind":"enable","row":"launch","enabled":true}}}' \
  | desktop_demo review > "$work/review.json"
```

An operation can be `queued`, `unknown`, `simulated`, `blocked` or `retired`. An uncertain operation never retries. Existing effect bytes and the matching attempt may corroborate the part. A missing effect leaves the operation uncertain. Changing a rule book, schedule or forwarding policy invalidates affected pending work even if later restored. Clearing decisions preserves operation keys. Removing a source clears dependent bytes and notices.

## Retention and alerts

The message list and recalls share a private archive. Masking conceals content in the owner display. It does not encrypt or erase stored bytes. Retention separately requires an enabled source, allowed chat, permitted sender and selected type. The types are `text`, `image`, `voice`, `sticker`, `video`, `location`, `card`, `applet`, `tap`, `music`, `file`, `bundle`, `quote`, `link`, `channel` and `unknown`. Unknown content is never forwarded. A tip alone cannot recover content. Disappearance without a tip leaves a missing-snapshot record. Temporary hiding also hides the related reminder.

A packet or transfer arrival carries no amount. A documented outcome requires a distinct evidence ID. Only a documented receipt with a positive integer amount contributes to totals, grouped by currency. A category override replaces the default alert settings and a chat override replaces the category. The account pause always wins. Quiet time suppresses new reminders while retaining eligible local history. The only alerts are rows in the private workspace.

The sidebar and Discover filters apply here only. Games uses visible mini program titles containing `game` or `游戏`. The Moments filter acts on explicit labels. Unknown posts remain visible. The demo players accept only the original [silent sample](../src/chatvault_mcp/desk/preview.mp4) built by [MakeClip.swift](../desktop/Fixtures/MakeClip.swift). Unmasking the chat sample requires an explicit settings review. Independent mute preferences are applied when each player opens.

The local link router validates HTTP or HTTPS and exact normalized domains. Import one domain and route per line, for example `reading.invalid side`. Choices are `side`, `window` and `browser`. The first two display supplied plain text. Browser handoff is manual. No network request, browser launch, download or automatic redirect occurs. Only an explicit selection increments a host count. Paths, queries and pasted text stay out of the database.

## Read-only stdio tools

Enable `--desktop-tools` explicitly on `mcp` or `companion client-config` with the initialized profile and trusted companion. This adds eight tools to the nine connection tools. Other optional catalogs remain independent. HTTP rejects this option. Include `login` in each call. Obtain it from initialization or `wechat_core_instances`. Use the exact registered `id` as `login.instance` and its `generation` as `login.generation`. A stale or different login is rejected.

| Name | Other arguments and result |
| --- | --- |
| `wechat_desktop_status` | Local profile, revision and enabled rule count |
| `wechat_desktop_evaluate` | A typed `message`. Returns a decision without reply text or a stored operation |
| `wechat_desktop_decisions` | Optional `query`, `status`, `peer`, `offset` and `limit`. Decisions contain no message bodies |
| `wechat_desktop_recalls` | Optional `offset` and `limit`. Evidence metadata only |
| `wechat_desktop_payments` | Optional `peer`, `offset` and `limit`. Counts without amounts |
| `wechat_desktop_notices` | Optional `limit`. One private placeholder per visible alert |
| `wechat_desktop_receipt` | A synthetic `operation_id`. Read only, without advancing or reconciling |
| `wechat_desktop_route` | A `url` and `kind` of `article` or `website`. No counter update |

Responses use `wechat.desktop.v1`. `native_verified`, `external_dispatch`, `network_used` and `live` stay false. Delivery is `not_applicable`. No MCP method here can observe events, approve changes, reveal private bodies, advance a rehearsal or change settings.

## Registered local copies

For a previously authorized [registered snapshot](COMPANION.md), `companion init-desktop` requires `--profile`, `--companion`, `--instance` and `--generation`. The profile needs read and event access, a current matching registration and its own visible actor in the directory. Only the new private workspace is writable. Retention and rules start off. An owner can opt into local retention and submit normalized observations. Matching records `local_only`. The workspace never turns a registered copy into a rehearsal destination.

A changed grant creates a separate view. Refresh, reselect and review the new configuration. Earlier data is inaccessible in the new view. Whole-account cleanup is a separate explicit action. The local databases and demo output directories are private to the operating-system user. Keep them out of source control and shared folders.

## Verify the window

Use the fresh demo profiles above. This command creates a new private directory, renders the actual SwiftUI views offscreen in English and Chinese and writes `check.json` and PNGs. It may create unconfirmed previews on the synthetic profile. It cannot confirm one. Keep these artifacts private. The check refuses registered profiles.

```sh
swift test --package-path desktop --scratch-path "$work/app" -c release -Xswiftc -warnings-as-errors
chatvault-mcp companion desktop --profile "$profile" --profile "$other" \
  --companion "$helper" --app "$desk" --verify-ui "$work/check"
```

With two profiles the check includes 32 views. Six cover the three maintenance tabs in both languages. It also writes six onboarding proof frames (`zh-guide-scope.png`, `zh-guide-messages.png`, `zh-guide-rule.png` and the matching `en-` files) outside the 32-view set and records `onboarding_views` and `onboarding_checks` in `check.json`. These drive the real guide navigation and show the prefilled sample message on **Reply rules**, without enabling or sending anything. Offscreen verification skips owner caches and cannot confirm a cleanup or check a release online. Check the account choices, keyboard routing, lock actions, available players and both color schemes. Only an unmasked chat video appears in the player checks. The generated clip contains no audio track. These checks do not establish human VoiceOver usability, native client behavior, external delivery or deployment. See the [acceptance table](ACCEPTANCE.md#p6--desktop-workspace) and [engineering record](PROGRESS.md).
