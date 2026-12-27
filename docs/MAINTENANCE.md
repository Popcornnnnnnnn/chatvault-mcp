# ChatVault MCP maintenance

Open **About and maintenance** from the app menu or the information button in the [desktop window](DESKTOP.md). The three tabs show project versions, local startup checks and the two caches eligible for review. These controls belong to the local owner. No MCP, HTTP or REST method can refresh a release or clear these files.

## Check this installation

```sh
chatvault-mcp maintenance about
chatvault-mcp maintenance diagnose
chatvault-mcp maintenance updates
chatvault-mcp maintenance cache
```

These commands work offline without a Desktop Chat 4.x account. The CLI returns JSON under `wechat.maintenance.v1`. The first two commands need no profile. They do not discover the client, load chat databases or change a workspace. `diagnose` checks the running Python version, installed distribution metadata and an in-memory SQLite FTS5 trigram query.

To check all components of a **trusted, initialized desktop demo**, use the paths from the [demo guide](DESKTOP.md#try-the-demo).

```sh
chatvault-mcp maintenance diagnose --strict --profile "$profile" \
  --companion "$helper" --app "$desk"
```

Only supply project programs you trust. The check runs the selected executables with `--build-info`. Selecting a profile also starts the helper on a private pipe and checks the local registration. An executable's self-description does not authenticate it. Use the kit integrity check before choosing a local build.

| Diagnostic | Meaning and next step |
| --- | --- |
| `ready` | The requested checks passed. Check the `checks` array to see what ran. Without a profile this says nothing about a registration. |
| `warning` | Package metadata is missing or differs from the imported version. Check which Python environment runs the command. A source checkout can be newer than its installed metadata. |
| `blocked` | At least one runtime, package component, workspace or registration prerequisite failed. Check the individual codes. |
| `store_busy` or `store_changed` | Wait for local writes to finish. Keep database journals and sidecars intact. |
| `unsupported_store` | Keep the original database. Select a project version that supports its schema. |
| `wrong_login`, `disabled` or `permission_denied` | Choose the bound instance and generation. Have the owner review its read and event grants. Another ready account cannot substitute. |
| `unsupported_build` or `unsupported_protocol` | Check the local registration and project components. An unknown combination stays unavailable. |

`--strict` returns exit code 1 for warnings and blocked results while retaining the JSON report. The window checks the selected workspace before loading its dashboard. It permits a metadata warning and blocks an incompatible desktop version. **Retry** rechecks the selection. The JSON report omits account IDs, paths and raw exception text.

## Compare two storage configurations

Before starting two legacy MCP workers on a POSIX host, run the check in the directory and shell environment you intend to use for both. Pass two private JSON files owned by the current user (mode `0600`, no links). Each file needs an explicit `db_dir`.

```sh
chatvault-mcp maintenance isolation "$config_a" "$config_b" --strict
```

The command reads the two configurations and compares resolved paths and filesystem metadata. It does not open databases, key files or media, start a client, or create stores. It reports field names only. With `--strict`, a conflict or an unreadable input exits with code 1. A blocked result might pair `runtime_dir` on one side with `media_export_dir` on the other. Move these settings to disjoint roots and check for inherited environment overrides before repeating the check. No files are moved for you.

The comparison includes the two configuration files, source account directories, snapshots, key file locations, runtime and export directories, archives, outbound ledgers and REST/MCP HTTP token paths. A shared `CHATVAULT_MCP_HTTP_TOKEN_FILE` or its legacy alias can block otherwise separate configurations. The check compares file locations and identities without reading token values. It detects equal paths, parent/child overlap and existing aliases. On macOS it conservatively treats case and Unicode spelling variants as equivalent, including on case-sensitive volumes. It does not scan descendants for individual links. A global `CHATVAULT_WXID` that would require account discovery stops the check.

`ready` applies only to the selected paths at the time of the check. Changing the working directory, environment, command-line overrides or files can change the result. The report cannot establish login identity, native client isolation or delivery. Prefer a separate [connection profile](COMPANION.md) per account for scoped reads.

## Compare a project release

`maintenance updates` uses only the existing cache. A missing check reports `not_checked`. An expired or future-dated check reports `stale`. An unverifiable record reports `invalid_cache`. These outcomes have `update_available: null`. A fresh record can report `available`, `current` or `ahead`.

To exercise comparison offline, supply one stable GitHub-style release object on standard input. This sample is synthetic. It leaves the cache untouched.

```sh
printf '%s\n' '{"tag_name":"v0.7.0","draft":false,"prerelease":false,"html_url":"https://github.com/Popcornnnnnnnn/chatvault-mcp/releases/tag/v0.7.0"}' \
  | chatvault-mcp maintenance updates --from-stdin
```

Online checks are optional. `maintenance updates --github` requests the public latest-release record on `api.github.com`. The desktop requires both `companion desktop --allow-update-check` and an explicit confirmation in the window. Neither startup nor opening the panel requests a release. A truthy `CHATVAULT_MCP_NO_UPDATE_CHECK` or a nonempty `CI` disables the request. `--verify-ui` rejects online mode.

The request uses a fixed project endpoint and carries no profile, conversation, token or authorization header. It follows no redirects. No installer runs. A failed request cannot certify freshness. A successful response with `cached: false` is a one-time comparison. The interactive CLI banner can still display an older advisory. Automatic refresh skips unrecognized records. The separate `upgrade` command remains independent.

## Review cleanup

Caches are shared by the current OS user across workspaces. Review one kind at a time. The window shows the number of files, byte count, consequences and remaining approval time. Cancel to leave files in place.

| Kind | Eligible content | Consequence |
| --- | --- | --- |
| `release` | A verified project release record at `~/.config/chatvault-mcp/update-check.json` | The last release check disappears. Custom cache locations stay protected. |
| `vision` | The current generated OCR executable in `~/.cache/chatvault-mcp/` plus its matching generation receipt | The next use may compile the helper again. Older unmarked helpers stay protected. |

Neither path scans directories recursively. The allowlist excludes messages, credentials, operation histories, media, private exports, models, search indexes, rules and settings. Symlinks, multiply linked entries, unknown contents and changed files are ineligible. Cleanup requires POSIX directory descriptors and locks. A failed ownership check is a reason to leave the file alone.

The following two steps use the owner CLI. Inspect the plan **before** deciding whether to run the second step. Use `vision` in place of `release` to review the other kind.

```sh
review_dir="$(mktemp -d)"
chatvault-mcp maintenance preview release > "$review_dir/plan.json"
cat "$review_dir/plan.json"
```

Only after approving the displayed scope, pass back the exact JSON within 120 seconds.

```sh
chatvault-mcp maintenance clear --confirm < "$review_dir/plan.json"
```

A changed or expired plan needs a fresh review. An old confirmation cannot remove a rebuilt file. `busy` means another process holds the directory lock. If cleanup reports `cleanup_incomplete`, inspect the inventory before doing anything else. A conflicting file may have been preserved in a private `.cache-review-*` directory. Never recursively clear a cache root or automatically retry an uncertain removal.

## Verify a local build

Use a clean Git checkout on macOS with Python 3.10+, an offline `uv` cache containing the build and locked runtime dependencies, and the Swift and macOS SDK toolchain. Run from the project root. A temporary environment receives the wheel. The system Python, the development environment and the desktop chat client installation remain untouched.

```sh
python -m tools.offline_kit build
```

On Python 3.10, an offline cache can have the locked `tomli` wheel without its registry index. If this prevents backend resolution, the builder uses the locked `dev` dependencies to prepare a separate temporary build environment. It still tests the wheel in a fresh runtime environment with no development extras. In a macOS sandbox that disallows nested Swift build sandboxes, `--already-isolated` keeps the outer isolation in force.

The default run discards its products. To keep a development kit, select a **new** child of an existing private directory. Keep the printed SHA-256 separately from the files. An existing output directory is never reused.

```sh
work="$(mktemp -d)"
python -m tools.offline_kit build --output "$work/kit"
```

To read back a kit, set `report_sha256` to the independently retained value from that build. The check reads the files without executing or unpacking them.

```sh
python -m tools.offline_kit check "$work/kit" --sha256 "$report_sha256"
```

The kit contains a wheel, source archive, `wechat-companion`, `wechat-desk` and `offline.json`. The builder checks the source archive against the commit, verifies the wheel inventory and `RECORD`, and builds the Swift programs from the checked source archive. The builder checks a nonempty image contrast range, keyboard actions and sample video decoding. A person still needs to assess visual quality and screen-reader usability. The installed wheel runs both CLI entry points, local maintenance, two synthetic registrations, four stdio catalogs and the bilingual offscreen check. The cleanup probe uses a temporary home and a synthetic receipt. Reopening that ledger must preserve the original uncertain attempt and refuse a second claim. Cross-profile requests, stale login generations and a revoked profile must fail. The other registration must remain ready.

`offline_passed` applies to that commit and tested platform. `integrity_checked` only verifies the saved bytes against the supplied digest. An independently retained digest can detect a changed file. It does not authenticate a distributor. A directory left by an interrupted run is incomplete. Keep it separate and select a new output location.

## Independent decisions

| Gate | Evidence still required |
| --- | --- |
| Client compatibility | Separate authorization for the exact OS, architecture, distribution, client build, companion protocol, actor scope and capability. Record the observed result and failures for each action. |
| System installation | Approval of the target machine, verified artifacts, destination, rollback and installed version readback. |
| Distribution | Separate approval of the version, provenance, signing requirements, audience and publication destination. |

The local report keeps `client_build` null. `demo-v1` identifies a synthetic registration. Selecting two profiles proves isolation within this project. It makes no claim about launching multiple clients or native account behavior. Repeat the [acceptance runbook](ACCEPTANCE.md#runbook) after changing a component or build.
