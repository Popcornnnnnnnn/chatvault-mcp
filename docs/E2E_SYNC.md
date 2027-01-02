# Encrypted export snapshots (#64)

Use `chatvault-mcp e2e-sync` to copy a reviewed, static directory between clients that share a passphrase. No account discovery, background watcher, update check or API server runs for these commands; the default relay is local files, while `--relay-url` contacts an HTTP object endpoint. The existing `chatvault-mcp sync` database workflow and the [experimental signed delta engine](E2E_SYNC_SPIKE.md) remain separate.

## Offline incremental demo

Run this self-test without a passphrase, account or export.

```sh
chatvault-mcp e2e-sync demo
```

The demo creates two synthetic devices and a local file relay in a private temporary directory. It ignores the snapshot options and reads no stdin. Each run generates fresh identities, keys and ciphertext. A successful run prints the same JSON summary.

```json
{"applied_a": 3, "applied_b": 3, "converged_before_revocation": true, "deferred_on_revoked": 2, "devices": 2, "ignored_revoked": 1, "receipt_verified": true, "recovered_outbox": 3, "replay_duplicates": 3}
```

1. A enrolls B. Both devices independently update a watermark, a setting and a receipt. Each applies its own changes first.
2. B receives A's three signed, encrypted changes and reopens from disk with its temporary recovery key. It recognizes all three changes replayed in reverse order and sends its own pending batch. Both devices must agree on the highest watermark, the setting chosen by the device ID tie-break and the `sent` receipt over `staged`. No message is sent.
3. A revokes B and rotates the key. B defers both the control record and the next update. A ignores B's subsequent old-key write. Previously shared data remains accessible to B.

A verification failure exits nonzero without a success report. The demo removes its temporary files on normal exit and handled errors. An abrupt process termination can leave synthetic state behind. The [delta prototype](E2E_SYNC_SPIKE.md) stores local materialized state in plaintext. It has no access to a real archive or outbound ledger through this command. The snapshot commands below still exchange whole exports and use a separate format.

## Try two clients

Run these commands from a fresh working directory. Enter the same strong, unique passphrase at each hidden prompt. Keep it in a password manager. Losing it means losing access.

```sh
mkdir export
printf '%s\n' '{"text":"synthetic example"}' > export/archive.jsonl

chatvault-mcp e2e-sync --state-dir client-a --relay relay init
chatvault-mcp e2e-sync --state-dir client-a --relay relay diff export
chatvault-mcp e2e-sync --state-dir client-a --relay relay push export

chatvault-mcp e2e-sync --state-dir client-b --relay relay init
chatvault-mcp e2e-sync --state-dir client-b --relay relay status
chatvault-mcp e2e-sync --state-dir client-b --relay relay pull restored-b
cmp export/archive.jsonl restored-b/archive.jsonl

printf '%s\n' '{"text":"second example"}' >> restored-b/archive.jsonl
chatvault-mcp e2e-sync --state-dir client-b --relay relay push restored-b
chatvault-mcp e2e-sync --state-dir client-a --relay relay pull restored-a
```

For ChatVault data, use a fresh directory containing only the intended files, for example the result of `chatvault-mcp export jsonl --redact --output export/archive.jsonl`. Review it before pushing. **Every file, including hidden files, is shared with all passphrase holders.** Sync applies no additional privacy filters. Keep credentials, configuration, live databases and their sidecars out of this directory. Pull produces plaintext files for inspection, with no automatic import or changes to running databases.

- Options go before the subcommand. Without options, the client and relay live under `~/.local/share/chatvault-mcp/e2e/` in separate `client` and `relay` directories. Use a dedicated `--state-dir` for each client and vault. Share only `--relay`. Keep both directories separate from the export and restore trees.
- `--relay-url URL` uses an HTTP(S) object endpoint instead of `--relay`; an empty value is an error. Set `CHATVAULT_E2E_RELAY_TOKEN` to send an optional `Authorization: Bearer` header; the token is not printed. The server must implement atomic conditional writes: `GET` returns the opaque blob or 404; `PUT` must complete atomically before responding, succeeding with 200/201/204 only for the supplied `If-None-Match: *` (absent head) or strong `If-Match: "<sha256 hex>"` (current head), and returning 404/409/412 when the base is missing or mismatched. Redirects are not followed. The client sends only ciphertext and never prints the URL or token. No relay service is bundled.
- `init` creates revision zero if the relay is empty. Otherwise it authenticates and pins the existing head. Compare the returned `vault_id` with a trusted client out of band before sharing data. An existing client refuses reinitialization.
- Successful commands emit JSON containing `vault_id`, `local_version`, `relay_version` and `needs_pull`. A client joining a populated vault starts with `local_version: null`. `status` authenticates the whole snapshot without advancing the checkpoint. Versions describe the last accepted snapshot, independent of subsequent edits to a directory.
- `diff SOURCE` previews a push without writing anything. It compares SOURCE with the authenticated relay head, not the tree remembered in the local checkpoint, and prints `direction: "source_to_relay"`, file counts `added`, `changed`, `removed` and `unchanged`, plus `needs_pull`. Files only in SOURCE would be added to the relay; files in both with different bytes would change; files only in the relay snapshot would be removed; identical paths and bytes are unchanged. Directories are not counted. A stale checkpoint can still preview and reports `needs_pull: true`. Checkpoints, relay, SOURCE and plaintext output remain untouched. Failures exit nonzero without names, content, hashes or paths.
- `push SOURCE` replaces the **entire** snapshot. Unchanged bytes and names leave the version unchanged. On a stale base or failed conditional write, pull into a fresh directory, review both copies, merge manually and push the reconciled tree. Pulling enables the next push from any explicit source, so double-check that choice. There is no force flag.
- `pull OUTPUT` requires a new directory under an existing trusted parent. Even an empty existing directory is refused. Authentication and manifest checks precede creation. On ordinary write failures the client removes its partial tree. A crash can leave partial plaintext. Use the output only after a successful exit. POSIX directories and files use modes 0700 and 0600. Use a private parent with appropriate ACLs on Windows.
- An HTTP relay must enforce atomic compare-and-swap itself; the client can only detect mismatches. Use TLS and protect the bearer token when the relay is not on a trusted private network. As with any relay, it sees format, salt, object size, change timing and traffic patterns.
- For scripts, pipe one line from a trusted secret provider and add `--passphrase-stdin`. There is no passphrase argument or saved password. Errors exit nonzero. After interrupted writes, inspect `status` and any output before retrying. Publication and checkpoint writes are separate. If publication succeeded alone, pull to a fresh path before the next push.

## Topology and wire format

The Python API exports `SnapshotClient(state_dir, transport)`, `SnapshotStatus`, `SnapshotDiff`, `SnapshotConflict`, `SnapshotTransport`, `DirectoryTransport` and `HttpSnapshotTransport` from `chatvault_mcp.sync_e2e`. Client calls are `init(passphrase)`, `status(passphrase)`, `diff(passphrase, source)`, `push(passphrase, source)` and `pull(passphrase, output)`. A future transport needs only `local_root` (None for remote storage), `read()` returning bytes or None, and `compare_and_swap(expected, blob)`. Require an atomic conditional write against the SHA-256 digest of the previous blob, or create exclusively for None. Raise `SnapshotConflict` on mismatch. No filenames, passphrases or decryption operations belong in the transport. `HttpSnapshotTransport(url, token=..., timeout=15)` implements this contract with GET/PUT and ETag conditionals for a single opaque object.

The default transport holds a process lock across comparison and atomic replacement of `chatvault-snapshots/head.bin`. One object keeps the manifest and file bytes at the same revision. Use a single filesystem with coherent locks and atomic rename, such as a local directory or removable drive in sequential use. Asynchronous cloud-folder replicas cannot serialize concurrent writers. Keep independent backups. Only the current snapshot is retained.

Version 1 uses the spike's existing cryptographic helpers.

1. The clear header is eight ASCII bytes `CVSNAP01` followed by a random 16-byte salt. Derive a 32-byte key using PBKDF2-HMAC-SHA256 (UTF-8 passphrase, 600,000 iterations), then HKDF-SHA256 (same salt, info `chatvault.snapshot.v1`, 32 bytes). The shared vault ID is the first 32 hex characters of SHA-256 over ASCII `chatvault.snapshot.id.v1` followed by the derived key.
2. After the header come a fresh random 12-byte nonce and AES-256-GCM ciphertext with a 16-byte tag. The full header is authenticated as associated data. Plaintext contains a four-byte big-endian manifest length, canonical UTF-8 JSON manifest and concatenated file bytes. File names, directory layout, revision history and contents are encrypted together. The relay can observe format, salt, total size, changes and timing.
3. Manifest `entries` are ordered pairs of relative POSIX path and byte length (null for a directory). Parents precede children. `history` lists the lowercase SHA-256 hex digests of all earlier encrypted blobs in revision order. Its length is the version. A private encrypted checkpoint pins the last accepted version and digest, or the head observed at join. Clients reject missing heads, rollback and forks inconsistent with that pin, even across skipped revisions. First use, deleted or rolled-back checkpoints, and forks hidden from a client have no external freshness guarantee.

## Limits

This shared-passphrase protocol has one vault identity. Anyone with the passphrase and relay can read and author data. There is no individual device authentication, revocation, recovery, automatic merge, mobile client or independent security audit. The snapshot commands support local directory relays and one-object HTTP(S) relays; the experimental delta engine has no network adapter yet. To change access, create a fresh vault with a new passphrase and relay. Old copies remain accessible to prior holders.

Each operation processes the whole encrypted object in memory. Limits are 128 MiB of data, 4 MiB of manifest including history, 20,000 entries and 64 path components. Start a new vault before history fills the manifest. Use static, trusted local directories. Reads check individual files for changes but cannot provide a transaction across files. Links, special files, traversal paths and case or Unicode name collisions are rejected. Only names, file bytes and directory structure are preserved. Ownership, timestamps, executable bits and extended attributes are omitted.

Run `pytest -q tests/test_e2e_snapshot.py tests/test_e2e_http_transport.py tests/test_e2e_sync.py tests/test_sanitization.py` for synthetic coverage.
