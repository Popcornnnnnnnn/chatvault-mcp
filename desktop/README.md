# ChatVault Demo for macOS

Build a private, disposable copy of the [SwiftUI desktop](../docs/DESKTOP.md) on this Mac. It includes the companion, a standalone Python interpreter, the checked wheel and its locked runtime dependencies. Each launch creates two synthetic workspaces with sample messages. Closing the window discards the session. No account, key extraction, client configuration, network access or separate Python installation is needed to run the app.

## Build and check

Use a clean Git checkout, a logged-in macOS desktop session, the Swift and macOS SDK toolchain, uv-managed CPython 3.13 and a populated [offline build cache](../docs/MAINTENANCE.md#verify-a-local-build). From the repository root, run the following command to check and discard all products.

```sh
uv run --offline --no-project --managed-python --python 3.13 -m tools.offline_kit demo
```

To keep the app, choose a new output directory. Existing paths are refused.

```sh
work="$(mktemp -d)"
uv run --offline --no-project --managed-python --python 3.13 -m tools.offline_kit demo --output "$work/build"
app="$work/build/ChatVault Demo.app"
```

The builder runs the full offline kit checks, then starts the packaged launcher with `--check`. It prints JSON on success. Look for `state: first_launch_passed`, `profiles: 2`, `window.views: 32` and `external_dispatch: false`. A failed check exits nonzero. Only the app is retained with `--output`. Keep the whole bundle together in a private directory.

## Repeat the first-launch check

```sh
"$app/Contents/MacOS/ChatVaultDemo" --check
```

This runs the real SwiftUI window offscreen in English and Chinese, checks startup, controls, locking and silent video playback, and deletes the temporary home, workspaces and screenshots. The launcher accepts no profile or program overrides.

For a manual smoke test, open **ChatVault Demo.app** in Finder, select **demo-alpha** and follow or dismiss the local **Demo guide** (reopen it from the toolbar sparkle button), then inspect the sample inbox. Switch to **demo-bravo** with **⌘0**, then close the window and reopen the app to start fresh. Use synthetic input only.

This is a local development build for the build Mac. The offscreen check does not verify Finder launch, Gatekeeper, VoiceOver or a live client. Developer ID signing, notarization, installation, Windows packaging and public distribution remain separate work.
