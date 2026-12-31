# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""Owner-operated local source selection. No network, client writes or credential transport."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any
from uuid import uuid4

import click

from chatvault_mcp.config import (
    Config, WeChatConfigError, _read_config_file_strict, config_path, discover_accounts,
    get_app_dirs, get_user_home, load_send_config_fallback, resolve_config, resolve_imported_archive_path,
)
from chatvault_mcp.crypto.sync import CORE_QUERY_CATEGORIES, DatabaseCategory, SyncManager
from chatvault_mcp.db.media import MediaManager
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.doctor import _check_full_disk_access, _verify_keys_against_db_dir
from chatvault_mcp.importers.forward_zip import ImportedArchiveReader, ZipImportError, import_forward_zip
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import (
    PrivacyMetadataError, SessionMetaIndex, is_target_excluded, scoped_history_stats,
)
from chatvault_mcp.private_files import (
    _make_private_directory, _reject_path_symlinks, cross_process_file_lock, open_private_input, private_output,
)

_HINTS = {
    "selection_required": "Choose the account explicitly in chatvault-mcp setup --onboard.",
    "missing": "No local credentials. Authorize a local keys.json from your own account on this device.",
    "wrong_account": "Credentials do not match this selection. Check the account or choose a matching file.",
    "expired": "Previously verified credentials are missing or no longer match. Renew access locally.",
    "permission_denied": "Grant this terminal read access in OS privacy settings. Use an owner-only file (0600).",
    "unsupported": "No supported 4.x message store or credential format. Use an exported ZIP or the demo.",
    "offline": "Source unavailable. Open the desktop client locally or reconnect the original storage.",
    "revoked": "Access was revoked locally. Explicitly authorize again to reconnect.",
    "read_failed": "Could not read this source. Check local files and permissions.",
    "no_records": "No visible message records in this source.",
    "partial": "Only part of this source could be verified. Check the text, dates and local media below.",
    "cancelled": "Cancelled. No selection changed and no retry was scheduled.",
    "unconfigured": "Choose a source with chatvault-mcp setup --onboard.",
}


def _report(status: str, source: str = "none", **fields: Any) -> dict:
    return {
        "schema": "wechat.core.onboarding.v1", "source": source, "status": status,
        "ok": status in ("ready", "partial"), "hint": _HINTS.get(status),
        "account_match": "not_checked", "text_readable": "not_checked",
        "visible_dates": {"start": None, "end": None}, "media_sample": "not_checked",
        "sessions_found": 0, **fields,
    }


def _date(timestamp: int | None) -> str | None:
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat() if timestamp else None


def _results(source: str, count: int, text: bool, lo: int | None, hi: int | None,
             media: str, sessions: int, *, incomplete: bool = False) -> dict:
    complete = text and lo and hi and media in ("available", "no_sample") and not incomplete
    status = "ready" if complete else "partial" if count else "no_records"
    return _report(
        status, source, account_match="matched" if source == "local" else "not_applicable",
        text_readable="readable" if text else "no_sample", visible_dates={"start": _date(lo), "end": _date(hi)},
        media_sample=media, sessions_found=sessions,
    )


def _archive_results(cfg: Config, policy: PrivacyPolicy) -> dict:
    archive = ImportedArchiveReader(cfg.imported_archive_path)
    if not archive.available():
        return _report("offline", "zip")
    meta = SessionMetaIndex.empty()
    sessions = set()
    count, text, media, lo, hi = 0, False, "no_sample", None, None
    # The public archive reader maps SQL errors to empty results. Keep those states distinct here.
    with closing(archive._connect_ro()) as db:
        for row in db.execute("SELECT session, sender, ts, msg_type, body, attachments_json FROM imported_messages"):
            if not policy.is_empty and (is_target_excluded(policy, row["session"], meta)
                                        or is_target_excluded(policy, row["sender"], meta, is_group=False)):
                continue
            sessions.add(row["session"])
            count += 1
            text |= row["msg_type"] == "text" and bool(row["body"].strip())
            if (ts := row["ts"]) > 0:
                lo, hi = min(lo or ts, ts), max(hi or ts, ts)
            if media == "no_sample" and (items := json.loads(row["attachments_json"] or "[]")):
                media = "unavailable"
                name = items[0].get("zip_entry") if isinstance(items, list) and isinstance(items[0], dict) else None
                if name:
                    root = archive.db_path.parent / "media"
                    path = _reject_path_symlinks(root / name)
                    if path.is_relative_to(root) and path.is_file() and path.stat().st_size > 0:
                        media = "available"
    return _results("zip", count, text, lo, hi, media, len(sessions))


def _snapshot_results(cfg: Config, source: str, *, incomplete: bool = False) -> dict:
    policy = PrivacyPolicy.from_env_and_config(cfg)
    if source == "zip":
        return _archive_results(cfg, policy)
    with HistoryReader(cfg.decrypted_dir) as reader:
        stats = scoped_history_stats(policy, reader)
        if "messages" not in stats or not reader.shards.discover_shards():
            return _report("read_failed", source, account_match="matched" if source == "local" else "not_applicable")
        meta = SessionMetaIndex.build(reader, policy=policy) if not policy.is_empty else None

        def visible(row):
            return meta is None or (
                not is_target_excluded(policy, row["session"], meta)
                and policy.filter_message(row, meta.meta_map, _name_index=meta.name_index) is not None
            )

        text = False
        for chat in reader.list_chats(limit=25):
            session = chat["username"]
            if meta and is_target_excluded(policy, session, meta):
                continue
            rows = reader.get_messages(session, type_=1, limit=5, latest=True)["messages"]
            if any(visible(dict(row, session=session)) and (row.get("content") or "").strip() for row in rows):
                text = True
                break
        media = "no_sample"
        samples = reader.iter_media_messages(limit=1, visible=visible if meta else None)
        if samples:
            sample = samples[0]
            manager = MediaManager(reader=reader, wechat_base_dir=cfg.wechat_base_dir,
                                   keys_file=cfg.keys_file, account_id=cfg.wxid)
            result = manager.media_status(sample["session"], str(sample["server_id"]))
            media = "available" if result["media_bytes_available"] else "unavailable"
        return _results(source, stats["messages"], text, stats.get("from"), stats.get("to"),
                        media, stats["chats"], incomplete=incomplete)


def _credentials(db: Path, keys: Path, *, previous: bool) -> str:
    """Check only the selected source. A present file or an old snapshot is not a match."""
    try:
        _reject_path_symlinks(db)
        db.stat()
        message_dir = _reject_path_symlinks(db / "message")
        shards = {f"message/{p.name}" for p in message_dir.iterdir()
                  if re.fullmatch(r"message_[0-9]+[.]db", p.name) and not p.is_symlink() and p.is_file()}
        if not shards:
            return "unsupported"
    except PermissionError:
        return "permission_denied"
    except FileNotFoundError:
        return "unsupported" if db.exists() else "offline"
    try:
        if str(keys).startswith(("//", "\\\\")) or any(
            part.lower() in {"cloudstorage", "mobile documents", "onedrive", "dropbox", "icloud drive"}
            for part in keys.parts
        ):
            return "unsupported"
        keys = _reject_path_symlinks(keys)
        if os.name != "nt" and keys.stat().st_mode & 0o177:
            return "permission_denied"
        with open_private_input(keys, require_owner=True) as handle:
            entries = json.load(handle)
        if not isinstance(entries, dict) or not entries:
            return "unsupported"
        # A key for a contact or auxiliary store alone cannot authorize message history.
        messages = {key: entries[key] for key in shards.intersection(entries)}
        if not messages:
            return "expired" if previous else "unsupported"
        if any(not os.access(db / key, os.R_OK) for key in messages):
            return "permission_denied"
        checked, verified, mismatches = _verify_keys_against_db_dir(messages, db)
    except FileNotFoundError:
        return "expired" if previous else "missing"
    except PermissionError:
        return "permission_denied"
    except (ValueError, RecursionError, OSError):
        return "unsupported"
    if not checked:
        return "read_failed"
    if not verified or mismatches:
        return "expired" if previous else "wrong_account"
    if checked != len(messages):
        return "read_failed"
    return "matched"


def inspect_source(path: Path, data: dict) -> dict:
    grant = data.get("source_grant")
    if grant is None:
        return _report("unconfigured")
    if not isinstance(grant, dict) or grant.get("active") is not True:
        return _report("revoked")
    cfg = resolve_config(path, data)
    if grant["kind"] == "local":
        status = _credentials(cfg.db_dir, cfg.keys_file, previous=True)
        if status != "matched":
            return _report(status, "local", account_match=status)
    return _snapshot_results(cfg, grant["kind"], incomplete=grant.get("incomplete", False))


def _read(path: Path) -> dict:
    _reject_path_symlinks(path)
    return _read_config_file_strict(path)[1] if path.exists() else {}


def _save(path: Path, before: dict, updated: dict) -> None:
    with cross_process_file_lock(path):
        if _read(path) != before:
            raise click.ClickException("Configuration changed during setup. Review it before trying again.")
        with private_output(path, "w", replace=path.exists()) as handle:
            json.dump(updated, handle, indent=2)
            handle.write("\n")


def _connect(path: Path, before: dict, base: Path, *, db: Path | None = None,
             keys: Path | None = None, archive: Path | None = None) -> dict:
    kind = "zip" if archive else "local"
    root = base / uuid4().hex
    grant = {"kind": kind, "active": True, "id": root.name}
    updated = dict(before, source_grant=grant, wxid=db.parent.name if db else "",
                   db_dir=str(db or root / "decrypted"), keys_file=str(keys or root / "unused"),
                   imported_archive_path=str(root / "imported" / "imported.sqlite"),
                   recall_archive_path=str(root / "decrypted" / "recall-archive.sqlite"))
    for field in ("decrypted", "runtime", "decoded_image", "audio_export", "media_export"):
        updated[field + "_dir"] = str(root / field)
    # A new snapshot must not mix previously readable messages with a different login.
    # Keep unrelated client state (tokens and queues) across renewal of the same source.
    if db and before.get("db_dir") == str(db) and before.get("source_grant", {}).get("kind") == "local":
        updated["runtime_dir"] = before["runtime_dir"]
    cfg = resolve_config(path, updated)
    _make_private_directory(base, None)
    root.mkdir(mode=0o700)
    published = False
    try:
        if archive:
            import_forward_zip(archive, cfg.imported_archive_path, media_dir=root / "imported" / "media")
        else:
            summary = SyncManager(cfg).sync_all(categories=[*CORE_QUERY_CATEGORIES, DatabaseCategory.MEDIA])
            grant["incomplete"] = bool(summary.skipped or summary.failed)
            if not summary.synced:
                return _report("read_failed", kind, account_match="matched")
        report = _snapshot_results(cfg, kind, incomplete=grant.get("incomplete", False))
        if report["ok"] or report["status"] == "no_records":
            _save(path, before, updated)
            published = True
        return report
    finally:
        if not published:
            shutil.rmtree(root)


def _accounts(data: dict) -> tuple[list[Path], Path | None]:
    accounts = {a.db_storage_dir for a in discover_accounts()}
    selected = None
    if data.get("db_dir"):
        db = Path(data["db_dir"]).expanduser().resolve()
        if db.name == "db_storage" or (db / "db_storage").is_dir():
            selected = db if db.name == "db_storage" else db / "db_storage"
            accounts.add(selected)
    elif data.get("wxid"):
        matches = [db for db in accounts if db.parent.name == data["wxid"]]
        if len(matches) == 1:
            selected = matches[0]
    return sorted(accounts), selected


def _label(db: Path) -> str:
    # Disambiguate identical suffixes without disclosing the account or home directory.
    suffix = "".join(c for c in db.parent.name if c.isalnum())[-4:]
    return f"…{suffix} ({hashlib.sha256(os.fsencode(db)).hexdigest()[:8]})"


def source_overview(config_file: str | None, *, demo: bool = False) -> dict:
    """Inventory only. An activity rank is never evidence of an owner selection."""
    overview = {
        "source": "demo" if demo else "local", "supported_versions": "Desktop Chat 4.x, forwarded ZIP 4.1.13+",
        "access": ["sessions", "contacts", "messages", "local media"],
        "storage": "~/.local/share/chatvault-mcp/demo" if demo else "~/.local/share/chatvault-mcp/sources/",
        "cancel": "Leave the current selection unchanged. No automatic retry.", "alternatives": ["demo", "zip"],
        "state": "demo" if demo else "unconfigured", "accounts": [], "selected_account": None,
        "restart": "The saved selection is reused until changed or revoked.",
        "revoke": "chatvault-mcp setup --revoke",
    }
    if demo:
        return overview
    try:
        data = _read(config_path(config_file))
        grant = data.get("source_grant")
        if isinstance(grant, dict) and grant.get("kind") == "zip":
            return dict(overview, source="zip", state="selected" if grant.get("active") is True else "revoked")
        accounts, selected = _accounts(data)
        overview["accounts"] = [{"label": _label(db), "selected": db == selected} for db in accounts]
        if selected:
            overview.update(selected_account=_label(selected), state="selected" if selected.is_dir() else "offline")
            if data.get("wxid") and data["wxid"] != selected.parent.name:
                overview["state"] = "wrong_account"
        elif data.get("wxid") and not any(db.parent.name == data["wxid"] for db in accounts):
            overview["state"] = "offline"
        elif data.get("decrypted_dir") and not data.get("wxid"):
            overview.update(source="snapshot", state="selected")
        elif data.get("imported_archive_path") and not data.get("wxid"):
            overview.update(source="zip", state="selected")
        elif accounts:
            overview["state"] = "selection_required"
        if isinstance(grant, dict) and grant.get("active") is not True:
            overview["state"] = "revoked"
    except PermissionError:
        overview["state"] = "permission_denied"
    except (OSError, ValueError, RuntimeError, WeChatConfigError):
        overview["state"] = "read_failed"
    return overview


def verification_checks(config_file: str | None, query: dict, overview: dict, demo_dir: str | None) -> dict:
    """Add coverage to the original smoke check, including pre-onboarding configurations."""
    if "checks" in query:
        return query["checks"]
    source = query["source"]
    try:
        if source == "demo":
            from chatvault_mcp.demo import _build_demo_config, default_demo_dir

            root = Path(demo_dir).expanduser().resolve() if demo_dir else default_demo_dir()
            return _snapshot_results(_build_demo_config(root), "demo") if query["ok"] else _report("offline", "demo")
        if overview["state"] in (
            "offline", "revoked", "permission_denied", "read_failed", "wrong_account", "selection_required",
        ):
            return _report(overview["state"], overview["source"])
        cfg = load_send_config_fallback(config_file)
        if source == "imported_archive":
            cfg.imported_archive_path = resolve_imported_archive_path(cfg)
            return _snapshot_results(cfg, "zip")
        if overview["selected_account"]:
            path, data = _read_config_file_strict(config_file)
            cfg = resolve_config(path, data)
            status = _credentials(cfg.db_dir, cfg.keys_file, previous=False)
            if status != "matched":
                return _report(status, "local", account_match=status)
            return _snapshot_results(cfg, "local")
        if source == "decrypted":
            return _snapshot_results(cfg, "snapshot")
        return _report("unconfigured")
    except PermissionError:
        return _report("permission_denied")
    except (OSError, ValueError, OverflowError, RuntimeError, sqlite3.Error, PrivacyMetadataError, WeChatConfigError):
        return _report("read_failed")


def show_checks(result: dict) -> None:
    click.echo(f"{result['source']} — {result['status']}")
    if result["hint"]:
        click.echo(result["hint"])
    dates = result["visible_dates"]
    click.echo(f"Account match: {result['account_match']}\nText: {result['text_readable']}\n"
               f"Visible dates (UTC): {dates['start'] or 'unknown'} to {dates['end'] or 'unknown'}\n"
               f"Local media sample: {result['media_sample']}")


def _choose_account(before: dict) -> Path | None:
    choices, selected = _accounts(before)
    if not choices:
        return None
    for number, db in enumerate(choices, 1):
        marker = " (saved)" if db == selected else ""
        click.echo(f"  {number}. Local account {_label(db)}{marker}")
    number = click.prompt("Select account number (0 cancels)", type=click.IntRange(0, len(choices)), default=0)
    if not number:
        raise click.Abort()
    return choices[number - 1]


def _wizard(path: Path, before: dict) -> dict:
    dirs = get_app_dirs(home=get_user_home())
    base = _reject_path_symlinks(dirs.data_dir / "sources").resolve()
    click.echo(
        "Local Desktop Chat 4.x (macOS, Windows/Linux experimental), forwarded ZIP (4.1.13+) or synthetic demo.\n"
        "Reads the selected account's sessions, contacts, messages and local media. No network required.\n"
        f"Private snapshots and imported ZIP contents: {base}\nSelection and credential file reference: {path}\n"
        "Cancel before connecting to leave the current configuration unchanged. No automatic retries.\n"
        "Keep keys on this source device only. Never paste them into chat or include them in logs, diagnostics, "
        "cloud storage or transfers. Keep system protections enabled.\n"
        "Connecting replaces this configuration's source. Existing files remain on disk.\n"
        "Only connect a trusted client. Query results can be shared with its model.\n"
        "Restart reuses your saved source. Run chatvault-mcp setup --revoke to stop access."
    )
    grant = before.get("source_grant")
    choices = ["local", "zip", "demo", "cancel"]
    if grant is not None and (not isinstance(grant, dict) or grant.get("kind") not in ("local", "zip")
                              or not before.get("runtime_dir") or not before.get("db_dir")):
        return _report("unsupported")
    selected = None
    if before.get("db_dir") or before.get("wxid"):
        if not grant or grant.get("kind") != "zip":
            _, selected = _accounts(before)
            if selected:
                click.echo(f"Saved local account: {_label(selected)}")
    if selected or grant:
        choices.insert(0, "current")
    if grant and grant.get("active") is not True:
        click.echo(_HINTS["revoked"])
    db = None
    keys = default_keys = Path(before.get("keys_file") or dirs.keys_file).expanduser()
    action = click.prompt("Source", type=click.Choice(choices), default="cancel")
    while action != "cancel":
        if action == "demo":
            from chatvault_mcp.demo import create_demo_workspace

            return _snapshot_results(create_demo_workspace().config, "demo")
        if action == "zip":
            archive = click.prompt("Local forwarded ZIP path", hide_input=True)
            return _connect(path, before, base, archive=Path(archive).expanduser())
        if action == "current" and grant and grant.get("kind") == "zip":
            if grant.get("active") is True:
                return inspect_source(path, before)
            action = click.prompt("Reimport the ZIP to reconnect", type=click.Choice(choices[1:]), default="cancel")
            continue
        if action == "current":
            if selected and before.get("wxid") and before["wxid"] != selected.parent.name:
                click.echo(_HINTS["wrong_account"])
                action = click.prompt("Reselect", type=click.Choice(choices[1:]), default="cancel")
                continue
            db = selected
        elif action == "local":
            db = _choose_account(before)
        if db is None:
            denied = _check_full_disk_access(get_user_home(), None)["status"] == "fail"
            status = "permission_denied" if denied else "offline"
        else:
            previous = bool(grant and grant.get("kind") == "local" and str(db) == before.get("db_dir"))
            if action == "authorize":
                entry = click.prompt("Owner-only local keys.json path (never enter a key)", hide_input=True)
                keys = Path(entry).expanduser()
            elif action != "retry":
                keys = default_keys
            previous = previous and str(keys) == before.get("keys_file")
            status = _credentials(db, keys, previous=previous)
            if status == "matched":
                click.echo("Account matched locally. No new credential needed.")
                if previous and grant.get("active") is True:
                    return _snapshot_results(resolve_config(path, before), "local",
                                             incomplete=grant.get("incomplete", False))
                if not click.confirm("Create a private snapshot and connect this account?", default=False):
                    break
                return _connect(path, before, base, db=db, keys=keys.resolve())
        click.echo(f"{status} — {_HINTS[status]}")
        actions = ["local", "zip", "demo", "cancel"]
        if db is not None:
            click.echo("Choose authorize for a private keys.json already issued on this device, "
                       "or retry after granting local file access. Without one, choose zip or demo.")
            actions[:0] = ["authorize", "retry"]
        action = click.prompt("Continue locally or reselect", type=click.Choice(actions), default="cancel")
    return _report("cancelled")


def run_onboarding(config_file: str | None, *, revoke: bool, verify: bool, as_json: bool) -> dict:
    try:
        path = _reject_path_symlinks(config_path(config_file)).resolve()
        data = _read(path)
        if revoke:
            grant = data.get("source_grant")
            if not isinstance(grant, dict):
                return _report("unconfigured")
            _save(path, data, dict(data, source_grant=dict(grant, active=False)))
            return _report("revoked")
        if verify or as_json:
            return inspect_source(path, data)
        return _wizard(path, data)
    except (click.Abort, KeyboardInterrupt, EOFError):
        return _report("cancelled")
    except PermissionError:
        return _report("permission_denied")
    except WeChatConfigError:
        return _report("unsupported")
    except (OSError, ValueError, OverflowError, sqlite3.Error, ZipImportError, PrivacyMetadataError, RuntimeError):
        return _report("read_failed")
