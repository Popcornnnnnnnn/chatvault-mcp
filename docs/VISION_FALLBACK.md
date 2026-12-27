# Visible chat OCR on macOS

Use `chatvault-mcp vision` when the local database or its keys are unavailable. The command reads one visible WeChat window on demand. It never opens an account database, changes sync settings, starts a service, scrolls or raises the window.

## First run

Use macOS 14 or later with Xcode Command Line Tools and a macOS 14+ SDK. Install missing tools with `xcode-select --install`. The first invocation compiles a bundled Swift helper locally. Other CLI commands need no Swift installation.

1. Open the intended conversation in the main WeChat window. Leave it on screen and unminimized.
2. Run the permission check from the app that will run the command.

   ```sh
   chatvault-mcp vision --check
   ```

   The check never captures pixels or requests permission. If it reports `permission_denied`, enable the **launching app** (for example Terminal) under System Settings → Privacy & Security → Screen & System Audio Recording. Restart that app and retry. Accessibility access is unnecessary.
3. List candidate windows, then try a redacted snapshot.

   ```sh
   chatvault-mcp vision --list-windows
   chatvault-mcp vision --once
   ```

   The list contains IDs and sizes in points, without titles. The largest on-screen, normal-layer WeChat window wins by default. With multiple windows, add `--window-id 42` using the intended ID from the list. A window ID from a different app will fail.
4. Watch the same window for three polls, two seconds apart.

   ```sh
   chatvault-mcp vision --watch --interval 2 --max-polls 3
   ```

   Omit `--max-polls` to continue until Ctrl-C. The interval is an integer from 1 to 3600 seconds measured after each poll. Only one command runs at a time. Closing or hiding the window stops capture if it disappears from the on-screen list. Restart to choose a different window.

**Stop before switching chats or accounts.** The command tracks the window, not the person. It cannot apply archive contact filters or distinguish a chat switch from a scroll. The default crop targets the main window layout. Text from the header, sidebar, composer, overlays or other UI can enter the crop in different layouts. Adjust the bounds with `--viewport LEFT TOP RIGHT BOTTOM`, measured as fractions from the top left. Defaults are `0.34 0.08 0.932 0.77`.

## Reading results

Every poll writes and flushes one JSON object to stdout. The default is a single poll. The following synthetic example shows the first observation of a peer bubble.

```json
{"schema_version":1,"status":"updated","poll":1,"observed_at":1700000000.0,"resynced":true,"messages":[{"sender":"peer","confidence":0.91,"low_confidence":false}]}
```

- `observed_at` is local observation time in Unix seconds. It cannot establish when a message was sent.
- `updated` means OCR found bubbles. `messages` lists newly observed occurrences in reading order. The first nonempty poll includes the visible baseline. When the previous tail matches the new prefix, only appended bubbles appear, including repeated text.
- `resynced: true` means there was no overlap. The command suppresses recent repeats by sender and content for five minutes. Scrolling, edits and recognition errors can cause missing or duplicate observations.
- `unchanged` means identical pane pixels skipped OCR. `empty` means OCR found no bubbles. Both yield an empty array and preserve the previous bubble baseline.
- `sender` is a color-based estimate of `self` or `peer`. Green indicates self. Confidence is the lowest Vision confidence in the bubble. Values below 0.75 set `low_confidence`. Verify OCR and attribution before relying on them.

**Only request text in a private terminal.** Add `--show-text` to include a `text` field on each new message. Terminal scrollback, pipes, recording tools and redirected files may retain it.

```sh
chatvault-mcp vision --once --show-text
```

## Privacy and limits

ScreenCaptureKit captures a window in memory. The helper crops it before Vision recognition (Simplified Chinese and English). Default mode passes per-process tokens for matching instead of OCR text through the private pipe. The CLI omits tokens, hashes, images and titles. No screenshots or transcript are saved. A private compiled helper and an empty advisory lock live under `~/Library/Caches/chatvault-mcp/vision/`. Watch history is in memory and starts fresh on every invocation. No update check or network service is used.

The command does not backfill history, identify group members, decode media or merge anything into the archive. A dark theme, timestamps, cards, images and quotes may cause false detections. The Python [reconciliation module](../src/chatvault_mcp/vision/reconcile.py) can match caller-supplied database rows separately. The CLI has no such input and adds no MCP tools.

## Diagnostics

`--check` returns `status: ready` and `screen_recording: true` on success. This only verifies the helper and permission. `--list-windows` returns `status: ok` and a possibly empty `windows` array. Runtime failures emit `status: error` with a stable `reason`, a recovery `hint` and exit code 1. Invalid flags use Click usage errors on stderr and exit code 2.

| Reason | What to check |
| --- | --- |
| `window_not_found`, `minimized_or_too_small` | Restore the window, enlarge it to at least 200 × 240 pt and check the ID again. |
| `black_screen`, repeated `empty` | Check visibility, theme and crop. No OCR runs on nearly black panes. |
| `capture_busy` | Stop the existing watcher first. |
| `compiler_unavailable`, `build_failed` | Check the selected toolchain with `xcode-select -p` and `swiftc --version`. |
| `timeout`, `helper_failed` | Retry the permission check, then a single capture. Raw helper diagnostics are suppressed. |

For implementation and verification notes, see [the original spike](VISION_FALLBACK_SPIKE.md).
