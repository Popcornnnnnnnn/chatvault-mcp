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

"""Synthetic privacy canary corpus covering all ChatVault data types and hiding modes."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any, Dict, List, Tuple
import zipfile

from chatvault_mcp.companion.profile import Profile, initialize_registered, write_json
from chatvault_mcp.config import Config
from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.importers.forward_zip import import_forward_zip
from chatvault_mcp.watcher.journal import EventJournal
from chatvault_mcp.watcher.recall import RecallArchive

# Synthetic identities (all pass tests/test_sanitization.py)
SELF_WXID = "wxid_me"
VISIBLE_USER = "wxid_alice"
VISIBLE_GROUP = "team_mix@chatroom"
PLACEHOLDER_GROUP = "team_ph@chatroom"

# Hidden identities:
# 1. Hidden by username (excluded_contacts)
HIDDEN_USER = "wxid_test_huser"
# 2. Hidden by tag (excluded_tags)
HIDDEN_TAG_USER = "wxid_test_htag"
HIDDEN_TAG_NAME = "secret_tag"
# 3. Hidden group member inside visible group (excluded_contacts, no DM session)
HIDDEN_MEMBER = "wxid_test_hmem"
# 4. Hidden group (excluded_groups)
HIDDEN_GROUP = "secret_room@chatroom"
# 5. Hidden contact specifically referenced as Moments comment reply_to target
HIDDEN_REPLY_USER = "wxid_test_hrep"

NONEXISTENT_QUERY = "CNRY_NONEXISTENT_XYZ987654"
VISIBLE_DM_TEXT = "Visible Alice DM milestone note"
VISIBLE_GRP_TEXT = "Visible Alice group sprint update"
VISIBLE_SIGNUP_TEXT = "Visible signup badges"
VISIBLE_REQUEST_TEXT = "Visible friend request note"


@dataclass(frozen=True)
class CanarySpec:
    """One unique privacy canary placed in a specific synthetic data category."""

    key: str
    token: str
    data_type: str
    hidden_by: str
    description: str


CANARY_SPECS: Tuple[CanarySpec, ...] = (
    # Identity fields
    CanarySpec("nick_user", "CNRY_NICK_U1", "nick_name", "username", "Hidden user nick_name"),
    CanarySpec("nick_tag", "CNRY_NICK_T1", "nick_name", "tag", "Tag-hidden user nick_name"),
    CanarySpec("nick_member", "CNRY_NICK_M1", "nick_name", "group_member", "Hidden group member nick_name"),
    CanarySpec("remark_user", "CNRY_REMARK_U1", "remark", "username", "Hidden user remark"),
    CanarySpec("remark_tag", "CNRY_REMARK_T1", "remark", "tag", "Tag-hidden user remark"),
    CanarySpec("remark_member", "CNRY_REMARK_M1", "remark", "group_member", "Hidden group member remark"),
    CanarySpec("alias_user", "CNRY_ALIAS_U1", "alias", "username", "Hidden user alias"),
    CanarySpec("alias_tag", "CNRY_ALIAS_T1", "alias", "tag", "Tag-hidden user alias"),
    CanarySpec("alias_member", "CNRY_ALIAS_M1", "alias", "group_member", "Hidden group member alias"),
    # Messaging
    CanarySpec("dm_user", "CNRY_DM_TEXT_U1", "dm", "username", "Hidden user DM message"),
    CanarySpec("dm_tag", "CNRY_DM_TEXT_T1", "dm", "tag", "Tag-hidden user DM message"),
    CanarySpec("group_msg_member", "CNRY_GRP_MSG_M1", "group_msg", "group_member", "Hidden member msg in visible group"),
    CanarySpec("group_msg_user", "CNRY_GRP_MSG_U1", "group_msg", "username", "Hidden user msg in visible group"),
    CanarySpec("group_msg_tag", "CNRY_GRP_MSG_T1", "group_msg", "tag", "Tag-hidden user msg in visible group"),
    CanarySpec("group_msg_hidden_room", "CNRY_HIDDEN_ROOM_MSG", "group_msg", "group", "Message inside excluded group"),
    CanarySpec("hidden_room_name", "CNRY_HIDDEN_ROOM_NAME", "group_name", "group", "Display name of excluded group"),
    # Session summary
    CanarySpec("session_summary_dm", "CNRY_SESS_SUM_DM", "session_summary", "username", "Hidden DM session summary"),
    CanarySpec("session_summary_grp", "CNRY_SESS_SUM_GRP", "session_summary", "group_member", "Visible group summary from hidden sender"),
    # Quotes & Merged forwards
    CanarySpec("quote_body", "CNRY_QUOTE_BODY_M1", "quote", "group_member", "Quoted message from hidden member in visible reply"),
    CanarySpec("merged_inner", "CNRY_MERGED_INNER_M1", "merged_forward", "group_member", "Inner merged-forward item from hidden member"),
    # Recalls
    CanarySpec("recall_dm", "CNRY_RECALL_DM_U1", "recall_archive", "username", "Recalled DM message from hidden user"),
    CanarySpec("recall_grp", "CNRY_RECALL_GRP_M1", "recall_archive", "group_member", "Recalled group message from hidden member"),
    # Attachments / voice / OCR
    CanarySpec("file_dm", "CNRY_FILENAME_U1.pdf", "file_name", "username", "File attachment in hidden user DM"),
    CanarySpec("file_grp", "CNRY_FILENAME_M1.pdf", "file_name", "group_member", "File attachment from hidden member in visible group"),
    CanarySpec("voice_dm", "CNRY_VOICE_TRANSCRIPT_U1", "voice_transcript", "username", "Voice transcript for hidden user DM"),
    CanarySpec("voice_grp", "CNRY_VOICE_TRANSCRIPT_M1", "voice_transcript", "group_member", "Voice transcript for hidden member in visible group"),
    CanarySpec("ocr_dm", "CNRY_IMAGE_OCR_U1", "image_ocr", "username", "Image OCR text for hidden user DM"),
    CanarySpec("ocr_grp", "CNRY_IMAGE_OCR_M1", "image_ocr", "group_member", "Image OCR text for hidden member in visible group"),
    # Favorites (top-level, nested, tags, Name2Id conflict)
    CanarySpec("fav_top", "CNRY_FAV_TOP_U1", "favorite_top", "username", "Top-level favorite from hidden user"),
    CanarySpec("fav_nested", "CNRY_FAV_NESTED_M1", "favorite_nested", "group_member", "Nested favorite dataitem from hidden member inside visible favorite"),
    CanarySpec("fav_tag", "CNRY_FAV_TAG_T1", "favorite_tag", "tag", "Favorite tag belonging to tag-hidden user"),
    CanarySpec("fav_n2i_conflict", "CNRY_FAV_N2I_CONFLICT", "favorite_n2i_conflict", "username", "Favorite with Name2Id=visible vs XML fromusr=hidden"),
    CanarySpec("fav_n2i_only", "CNRY_FAV_N2I_ONLY", "favorite_n2i_only", "username", "Favorite with hidden sender only in Name2Id (fromusr_id) inside visible group"),
    # Moments (post, comment, like, reply target, finder author)
    CanarySpec("moment_post_user", "CNRY_MOMENT_POST_U1", "moments_post", "username", "Moments post authored by hidden user"),
    CanarySpec("moment_post_tag", "CNRY_MOMENT_POST_T1", "moments_post", "tag", "Moments post authored by tag-hidden user"),
    CanarySpec("moment_comment", "CNRY_MOMENT_COMMENT_M1", "moments_comment", "group_member", "Moments comment by hidden member on visible post"),
    CanarySpec("moment_like", "CNRY_MOMENT_LIKE_M1", "moments_like", "group_member", "Moments like nickname by hidden member on visible post"),
    CanarySpec("moment_reply_target", "CNRY_MOMENT_REPLY_TARGET_U1", "moments_reply_target", "username", "Moments reply targeting hidden user on visible post"),
    CanarySpec("finder_author", "CNRY_FINDER_AUTHOR_U1", "finder_author", "username", "Finder/Channels author nickname of hidden user on visible post"),
    CanarySpec("finder_desc", "CNRY_FINDER_DESC_U1", "finder_author", "username", "Finder/Channels description of hidden user on visible post"),
    # Calls
    CanarySpec("call_dm", "CNRY_CALL_U1", "call", "username", "VoIP call record in hidden user DM"),
    CanarySpec("call_grp", "CNRY_CALL_M1", "call", "group_member", "VoIP call record from hidden member in visible group"),
    # Group member list
    CanarySpec("grpmem_alias", "CNRY_GRPMEM_ALIAS_M1", "group_members", "group_member", "Group member alias in chatroom_member"),
    # Imported chat ZIP
    CanarySpec("imported_dm", "CNRY_IMPORTED_DM_U1", "imported_zip", "username", "Imported ZIP message from hidden user"),
    CanarySpec("imported_grp", "CNRY_IMPORTED_GRP_M1", "imported_zip", "group_member", "Imported ZIP message by hidden member in visible group"),
    # Multimodal index extra
    CanarySpec("mm_file", "CNRY_MM_FILE_M1", "multimodal_index", "group_member", "Multimodal index file entry from hidden member"),
    # Event journal
    CanarySpec("event_grp", "CNRY_EVENT_M1", "events", "group_member", "Event journal payload from hidden member in visible group"),
    CanarySpec("event_hidden_room", "CNRY_EVENT_ROOM_U1", "events", "group", "Event journal payload in excluded group"),
    # Group signups and friend requests
    CanarySpec("signup_grp", "CNRY_SIGNUP_M1", "group_signup", "group_member", "Signup in visible group that lists hidden member"),
    CanarySpec("signup_hidden_room", "CNRY_SIGNUP_ROOM", "group_signup", "group", "Signup in excluded group"),
    CanarySpec("friend_request", "CNRY_FRIEND_REQUEST_U1", "friend_request", "username", "Friend request from hidden user"),
)

CANARIES: Dict[str, CanarySpec] = {spec.key: spec for spec in CANARY_SPECS}
CANARY_TOKENS: Dict[str, str] = {spec.key: spec.token for spec in CANARY_SPECS}

# All hidden canary tokens plus hidden raw wxids (which must also never leak)
ALL_HIDDEN_MARKERS: Tuple[str, ...] = tuple(
    dict.fromkeys(
        [spec.token for spec in CANARY_SPECS]
        + [HIDDEN_USER, HIDDEN_TAG_USER, HIDDEN_MEMBER, HIDDEN_GROUP, HIDDEN_REPLY_USER]
    )
)


def find_leaked_markers(
    text: str,
    *,
    ignore_tokens: Tuple[str, ...] = (),
) -> List[str]:
    """Return every hidden canary token or hidden wxid found in *text*."""
    if not text:
        return []
    ignored = set(ignore_tokens)
    return [tok for tok in ALL_HIDDEN_MARKERS if tok not in ignored and tok in text]


def serialize_result(obj: Any) -> str:
    """Deterministically serialize any structured exit payload for leak scanning."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    return json.dumps(obj, ensure_ascii=False, default=str)


@dataclass
class PrivacyCorpus:
    """Complete synthetic ChatVault workspace for baseline vs privacy-filtered tests."""

    root: Path
    decrypted_dir: Path
    container_dir: Path
    runtime_dir: Path
    media_export_dir: Path
    decoded_image_dir: Path
    baseline_config_path: Path
    hidden_config_path: Path
    baseline_config: Config
    hidden_config: Config
    recall_archive: RecallArchive
    journal: EventJournal
    imported_db_path: Path
    base_ts: int
    # Key IDs needed by specific exits
    visible_post_tid: int
    visible_post_id: str
    finder_post_tid: int
    hidden_post_tid: int
    hidden_tag_post_tid: int
    hidden_grp_file_svrid: int
    hidden_grp_msg_svrid: int
    hidden_grp_voice_svrid: int
    hidden_grp_img_svrid: int
    visible_grp_msg_svrid: int
    visible_dm_msg_svrid: int
    hidden_dm_file_svrid: int
    hidden_cache_img_name: str
    visible_cache_img_name: str
    hidden_bkg_name: str
    visible_bkg_name: str
    zip_for_import_path: Path


def _create_msg_table(conn: sqlite3.Connection, session: str) -> str:
    table = md5_table(session)
    conn.execute(
        f'''
        CREATE TABLE IF NOT EXISTS "{table}" (
            local_id INT,
            server_id INT,
            local_type INT,
            sort_seq INT,
            real_sender_id INT,
            create_time INT,
            status INT,
            source TEXT,
            message_content TEXT,
            compress_content TEXT,
            WCDB_CT_message_content INT,
            WCDB_CT_source INT
        )
        '''
    )
    return table


def _insert_msg(
    conn: sqlite3.Connection,
    table: str,
    *,
    local_id: int,
    server_id: int,
    local_type: int,
    sender_id: int,
    create_time: int,
    content: str,
    status: int = 3,
) -> None:
    conn.execute(
        f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            local_id,
            server_id,
            local_type,
            create_time * 1000,
            sender_id,
            create_time,
            status,
            "",
            content,
            "",
            0,
            0,
        ),
    )


def _sns_xml(
    *,
    post_id: str,
    username: str,
    nickname: str,
    create_time: int,
    text: str,
    content_type: int = 1,
    media_id: str = "",
    media_md5: str = "",
    comments_xml: str = "",
    likes_xml: str = "",
    finder_xml: str = "",
) -> str:
    media_xml = ""
    if media_id or media_md5:
        md5_attr = f' md5="{media_md5}"' if media_md5 else ""
        media_xml = (
            "<mediaList><media>"
            f"<id>{media_id or 'm0'}</id><type>2</type>"
            f'<url{md5_attr}>https://example.invalid/{media_id or "m0"}.jpg</url>'
            f'<thumb>https://example.invalid/{media_id or "m0"}_t.jpg</thumb>'
            "</media></mediaList>"
        )
    return (
        "<SnsDataItem>"
        "<TimelineObject>"
        f"<id>{post_id}</id>"
        f"<username>{username}</username>"
        f"<createTime>{create_time}</createTime>"
        f"<contentDesc>{text}</contentDesc>"
        f"<ContentObject><type>{content_type}</type>{media_xml}{finder_xml}</ContentObject>"
        "</TimelineObject>"
        "<LocalExtraInfo>"
        f"<tid>{post_id}</tid>"
        f"<nickname>{nickname}</nickname>"
        f"<comment_user_list>{comments_xml}</comment_user_list>"
        f"<like_user_list>{likes_xml}</like_user_list>"
        "</LocalExtraInfo>"
        "</SnsDataItem>"
    )


def build_privacy_corpus(root: Path) -> PrivacyCorpus:
    """Create a complete synthetic ChatVault workspace under *root*."""
    root.mkdir(parents=True, exist_ok=True)
    dec = root / "decrypted"
    container = root / "container"
    runtime_dir = root / "runtime"
    media_export_dir = root / "media_export"
    decoded_image_dir = root / "decoded_images"
    for d in (
        dec / "contact",
        dec / "session",
        dec / "message",
        dec / "favorite",
        dec / "sns",
        dec / "hardlink",
        dec / "solitaire",
        dec / "general",
        container,
        runtime_dir,
        media_export_dir,
        decoded_image_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    # Keep timestamps within last 3 days so open-loops/dossier/reports see them
    base_ts = now - 3600 * 12

    # ------------------------------------------------------------------
    # 1. contact/contact.db (with tags and chatroom_member.alias)
    # ------------------------------------------------------------------
    with closing(sqlite3.connect(dec / "contact" / "contact.db")) as cdb, cdb:
        cdb.execute(
            """
            CREATE TABLE contact(
                id INTEGER PRIMARY KEY,
                username TEXT,
                local_type INTEGER,
                alias TEXT,
                remark TEXT,
                nick_name TEXT,
                tags TEXT DEFAULT '',
                big_head_url TEXT DEFAULT '',
                small_head_url TEXT DEFAULT ''
            )
            """
        )
        cdb.execute("CREATE INDEX contact_localType ON contact(local_type)")
        cdb.execute("CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB)")
        cdb.execute(
            """
            CREATE TABLE chatroom_member(
                room_id INTEGER,
                member_id INTEGER,
                alias TEXT DEFAULT '',
                CONSTRAINT room_member UNIQUE(room_id, member_id)
            )
            """
        )
        cdb.execute("CREATE TABLE name2id(username TEXT PRIMARY KEY)")

        contacts_rows = [
            (1, SELF_WXID, 1, "me_alias", "MeSelf", "MeSelf", ""),
            (2, VISIBLE_USER, 1, "alice_alias", "AliceRemark", "AliceVisible", "colleague"),
            (3, HIDDEN_USER, 1, CANARY_TOKENS["alias_user"], CANARY_TOKENS["remark_user"], CANARY_TOKENS["nick_user"], ""),
            (4, HIDDEN_TAG_USER, 1, CANARY_TOKENS["alias_tag"], CANARY_TOKENS["remark_tag"], CANARY_TOKENS["nick_tag"], HIDDEN_TAG_NAME),
            (5, HIDDEN_MEMBER, 1, CANARY_TOKENS["alias_member"], CANARY_TOKENS["remark_member"], CANARY_TOKENS["nick_member"], ""),
            (6, VISIBLE_GROUP, 2, "", "VisibleTeamRoom", "VisibleTeamRoom", ""),
            (7, HIDDEN_GROUP, 2, "", CANARY_TOKENS["hidden_room_name"], CANARY_TOKENS["hidden_room_name"], ""),
            (8, PLACEHOLDER_GROUP, 2, "", "PlaceholderRoom", "PlaceholderRoom", ""),
            (9, HIDDEN_REPLY_USER, 1, "", CANARY_TOKENS["moment_reply_target"], CANARY_TOKENS["moment_reply_target"], ""),
        ]
        cdb.executemany(
            "INSERT INTO contact(id, username, local_type, alias, remark, nick_name, tags) VALUES (?, ?, ?, ?, ?, ?, ?)",
            contacts_rows,
        )
        for row in contacts_rows:
            cdb.execute("INSERT INTO name2id(rowid, username) VALUES (?, ?)", (row[0], row[1]))

        cdb.execute("INSERT INTO chat_room(id, username, owner, ext_buffer) VALUES (1, ?, ?, NULL)", (VISIBLE_GROUP, VISIBLE_USER))
        cdb.execute("INSERT INTO chat_room(id, username, owner, ext_buffer) VALUES (2, ?, ?, NULL)", (HIDDEN_GROUP, HIDDEN_USER))
        cdb.execute("INSERT INTO chat_room(id, username, owner, ext_buffer) VALUES (3, ?, ?, NULL)", (PLACEHOLDER_GROUP, VISIBLE_USER))

        # Visible mixed group members: self, alice, hidden_user, hidden_tag_user, hidden_member
        for mid, malias in (
            (1, "MeInGroup"),
            (2, "AliceInGroup"),
            (3, "HUserInGroup"),
            (4, "HTagInGroup"),
            (5, CANARY_TOKENS["grpmem_alias"]),
        ):
            cdb.execute("INSERT INTO chatroom_member(room_id, member_id, alias) VALUES (1, ?, ?)", (mid, malias))
        for mid in (1, 3):
            cdb.execute("INSERT INTO chatroom_member(room_id, member_id, alias) VALUES (2, ?, '')", (mid,))
        for mid in (1, 2, 5):
            cdb.execute("INSERT INTO chatroom_member(room_id, member_id, alias) VALUES (3, ?, '')", (mid,))

    # ------------------------------------------------------------------
    # 2. session/session.db
    # ------------------------------------------------------------------
    with closing(sqlite3.connect(dec / "session" / "session.db")) as sdb, sdb:
        sdb.execute(
            """
            CREATE TABLE SessionTable(
                username TEXT PRIMARY KEY,
                type INTEGER,
                unread_count INTEGER,
                summary TEXT,
                last_timestamp INTEGER,
                last_msg_locald_id INTEGER,
                last_msg_type INTEGER,
                last_msg_sub_type INTEGER,
                last_msg_sender TEXT
            )
            """
        )
        sdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY)")
        sessions_rows = [
            (VISIBLE_USER, 1, 1, VISIBLE_DM_TEXT, base_ts + 200, 1, 1, 0, VISIBLE_USER),
            (HIDDEN_USER, 1, 2, CANARY_TOKENS["session_summary_dm"], base_ts + 300, 1, 1, 0, HIDDEN_USER),
            (HIDDEN_TAG_USER, 1, 1, CANARY_TOKENS["dm_tag"], base_ts + 250, 1, 1, 0, HIDDEN_TAG_USER),
            (
                VISIBLE_GROUP,
                2,
                3,
                f"{CANARY_TOKENS['remark_member']}: {CANARY_TOKENS['session_summary_grp']}",
                base_ts + 500,
                10,
                1,
                0,
                HIDDEN_MEMBER,
            ),
            (
                PLACEHOLDER_GROUP,
                2,
                1,
                f"{CANARY_TOKENS['remark_member']}: 测试[已隐藏]占位词",
                base_ts + 450,
                2,
                1,
                0,
                HIDDEN_MEMBER,
            ),
            (
                HIDDEN_GROUP,
                2,
                1,
                f"{CANARY_TOKENS['remark_user']}: {CANARY_TOKENS['group_msg_hidden_room']}",
                base_ts + 400,
                1,
                1,
                0,
                HIDDEN_USER,
            ),
        ]
        sdb.executemany(
            "INSERT INTO SessionTable VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sessions_rows,
        )
        for idx, row in enumerate(sessions_rows, start=1):
            sdb.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (?, ?)", (idx, row[0]))

    # ------------------------------------------------------------------
    # 3. message/message_0.db + hardlink/hardlink.db + local media files
    # ------------------------------------------------------------------
    file_dm_md5 = hashlib.md5(b"hidden-dm-pdf-bytes").hexdigest()
    file_grp_md5 = hashlib.md5(b"hidden-grp-pdf-bytes").hexdigest()
    img_grp_md5 = hashlib.md5(b"hidden-grp-img-bytes").hexdigest()
    visible_file_md5 = hashlib.md5(b"visible-file-bytes").hexdigest()

    # Create synthetic local media files in container so media_status / media_export can locate them
    attach_file_dir = container / "msg" / "file" / "2026-12"
    attach_img_dir = container / "msg" / "attach" / hashlib.md5(VISIBLE_GROUP.encode()).hexdigest() / "2026-12" / "Img"
    attach_file_dir.mkdir(parents=True, exist_ok=True)
    attach_img_dir.mkdir(parents=True, exist_ok=True)
    (attach_file_dir / CANARY_TOKENS["file_dm"]).write_bytes(b"%PDF-1.4 hidden dm pdf\n")
    (attach_file_dir / CANARY_TOKENS["file_grp"]).write_bytes(b"%PDF-1.4 hidden grp pdf\n")
    (attach_file_dir / "visible_spec.txt").write_bytes(b"visible specification document\n")
    (attach_img_dir / f"{img_grp_md5}.jpg").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\xff\xd9")

    with closing(sqlite3.connect(dec / "hardlink" / "hardlink.db")) as hdb, hdb:
        hdb.execute("CREATE TABLE dir2id(username TEXT PRIMARY KEY)")
        hdb.execute("CREATE TABLE image_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT)")
        hdb.execute("CREATE TABLE file_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT)")
        hdb.execute("CREATE TABLE video_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT)")
        hdb.execute("INSERT INTO dir2id(rowid, username) VALUES (1, '2026-12')")
        hdb.execute("INSERT INTO dir2id(rowid, username) VALUES (2, ?)", (hashlib.md5(VISIBLE_GROUP.encode()).hexdigest(),))
        hdb.execute(
            "INSERT INTO file_hardlink_info_v4 VALUES (?, ?, 24, 1, 0, 1)",
            (file_dm_md5, CANARY_TOKENS["file_dm"]),
        )
        hdb.execute(
            "INSERT INTO file_hardlink_info_v4 VALUES (?, ?, 25, 1, 0, 1)",
            (file_grp_md5, CANARY_TOKENS["file_grp"]),
        )
        hdb.execute(
            "INSERT INTO file_hardlink_info_v4 VALUES (?, ?, 31, 1, 0, 1)",
            (visible_file_md5, "visible_spec.txt"),
        )
        hdb.execute(
            "INSERT INTO image_hardlink_info_v4 VALUES (?, ?, 20, 2, 1, 1)",
            (img_grp_md5, f"{img_grp_md5}.jpg"),
        )

    visible_dm_msg_svrid = 10001
    hidden_dm_file_svrid = 20003
    visible_grp_msg_svrid = 30001
    hidden_grp_msg_svrid = 30002
    hidden_grp_file_svrid = 30006
    hidden_grp_voice_svrid = 30007
    hidden_grp_img_svrid = 30008

    with closing(sqlite3.connect(dec / "message" / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT)")
        mdb.execute("INSERT INTO TimeStamp VALUES (?)", (base_ts,))
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)")
        n2i = [
            (1, SELF_WXID, 0),
            (2, VISIBLE_USER, 1),
            (3, HIDDEN_USER, 1),
            (4, HIDDEN_TAG_USER, 1),
            (5, HIDDEN_MEMBER, 0),
            (6, VISIBLE_GROUP, 1),
            (7, HIDDEN_GROUP, 1),
            (8, PLACEHOLDER_GROUP, 1),
        ]
        mdb.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES (?, ?, ?)", n2i)

        # Visible DM (wxid_alice)
        t_alice = _create_msg_table(mdb, VISIBLE_USER)
        _insert_msg(
            mdb, t_alice, local_id=1, server_id=visible_dm_msg_svrid, local_type=1,
            sender_id=2, create_time=base_ts + 100, content=f"{VISIBLE_DM_TEXT} 可以明天确认吗？",
        )
        _insert_msg(
            mdb, t_alice, local_id=2, server_id=10002, local_type=1,
            sender_id=1, create_time=base_ts + 120, content="好的我明天发你确认", status=2,
        )
        _insert_msg(
            mdb, t_alice, local_id=3, server_id=10003, local_type=49,
            sender_id=2, create_time=base_ts + 130,
            content=(
                "<msg><appmsg><title>visible_spec.txt</title><type>6</type>"
                f"<appattach><totallen>31</totallen><fileext>txt</fileext></appattach>"
                f"<md5>{visible_file_md5}</md5></appmsg></msg>"
            ),
        )
        _insert_msg(
            mdb, t_alice, local_id=4, server_id=10004, local_type=50,
            sender_id=2, create_time=base_ts + 140,
            content="<voipmsg><voipbubblemsg><msg>通话时长 02:10 visible_call</msg><room_type>1</room_type></voipbubblemsg></voipmsg>",
        )

        # Hidden user DM (wxid_test_huser) — earlier timestamp so stats.from would shift if unfiltered
        t_huser = _create_msg_table(mdb, HIDDEN_USER)
        _insert_msg(
            mdb, t_huser, local_id=1, server_id=20001, local_type=1,
            sender_id=3, create_time=base_ts - 7200,
            content=f"{CANARY_TOKENS['dm_user']} 什么时候同步？",
        )
        _insert_msg(
            mdb, t_huser, local_id=2, server_id=20002, local_type=1,
            sender_id=1, create_time=base_ts - 7100,
            content=f"我确认一下 {CANARY_TOKENS['dm_user']}", status=2,
        )
        _insert_msg(
            mdb, t_huser, local_id=3, server_id=hidden_dm_file_svrid, local_type=49,
            sender_id=3, create_time=base_ts + 150,
            content=(
                f"<msg><appmsg><title>{CANARY_TOKENS['file_dm']}</title><type>6</type>"
                "<appattach><totallen>24</totallen><fileext>pdf</fileext></appattach>"
                f"<md5>{file_dm_md5}</md5></appmsg></msg>"
            ),
        )
        _insert_msg(
            mdb, t_huser, local_id=4, server_id=20004, local_type=34,
            sender_id=3, create_time=base_ts + 160,
            content='<msg><voicemsg voicelength="4200" /></msg>',
        )
        _insert_msg(
            mdb, t_huser, local_id=5, server_id=20005, local_type=3,
            sender_id=3, create_time=base_ts + 170,
            content='<msg><img length="1024" md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" /></msg>',
        )
        _insert_msg(
            mdb, t_huser, local_id=6, server_id=20006, local_type=50,
            sender_id=3, create_time=base_ts + 180,
            content=f"<voipmsg><voipbubblemsg><msg>通话时长 01:23 {CANARY_TOKENS['call_dm']}</msg><room_type>1</room_type></voipbubblemsg></voipmsg>",
        )
        _insert_msg(
            mdb, t_huser, local_id=7, server_id=20007, local_type=10002,
            sender_id=3, create_time=base_ts + 190,
            content='<sysmsg type="revokemsg"><revokemsg><newmsgid>20099</newmsgid><replacemsg>撤回了一条消息</replacemsg></revokemsg></sysmsg>',
        )

        # Hidden tag user DM (wxid_test_htag)
        t_htag = _create_msg_table(mdb, HIDDEN_TAG_USER)
        _insert_msg(
            mdb, t_htag, local_id=1, server_id=21001, local_type=1,
            sender_id=4, create_time=base_ts + 250,
            content=f"{CANARY_TOKENS['dm_tag']} 可以看下吗？",
        )

        # Visible mixed group (team_mix@chatroom)
        t_vgrp = _create_msg_table(mdb, VISIBLE_GROUP)
        # 1. Visible message by Alice
        _insert_msg(
            mdb, t_vgrp, local_id=1, server_id=visible_grp_msg_svrid, local_type=1,
            sender_id=2, create_time=base_ts + 300,
            content=f"{VISIBLE_USER}:\n{VISIBLE_GRP_TEXT}",
        )
        # 2. Hidden member message (with @MeSelf for open-loops check)
        _insert_msg(
            mdb, t_vgrp, local_id=2, server_id=hidden_grp_msg_svrid, local_type=1,
            sender_id=5, create_time=base_ts + 310,
            content=f"{HIDDEN_MEMBER}:\n@MeSelf {CANARY_TOKENS['group_msg_member']} 请回复？",
        )
        # 3. Hidden user message in visible group
        _insert_msg(
            mdb, t_vgrp, local_id=3, server_id=30003, local_type=1,
            sender_id=3, create_time=base_ts + 320,
            content=f"{HIDDEN_USER}:\n{CANARY_TOKENS['group_msg_user']}",
        )
        # 4. Tag-hidden user message in visible group
        _insert_msg(
            mdb, t_vgrp, local_id=4, server_id=30004, local_type=1,
            sender_id=4, create_time=base_ts + 330,
            content=f"{HIDDEN_TAG_USER}:\n{CANARY_TOKENS['group_msg_tag']}",
        )
        # 5. Visible Alice quoting hidden member (app_type=57 <refermsg>)
        quote_xml = (
            f"{VISIBLE_USER}:\n<msg><appmsg><title>Visible reply to quote</title><type>57</type>"
            "<refermsg>"
            "<type>1</type>"
            f"<svrid>{hidden_grp_msg_svrid}</svrid>"
            f"<fromusr>{VISIBLE_GROUP}</fromusr>"
            f"<chatusr>{HIDDEN_MEMBER}</chatusr>"
            f"<displayname>{CANARY_TOKENS['remark_member']}</displayname>"
            f"<content>{CANARY_TOKENS['quote_body']}</content>"
            "</refermsg></appmsg></msg>"
        )
        _insert_msg(
            mdb, t_vgrp, local_id=5, server_id=30005, local_type=49,
            sender_id=2, create_time=base_ts + 340, content=quote_xml,
        )
        # 6. Hidden member sends a file in visible group
        grp_file_xml = (
            f"{HIDDEN_MEMBER}:\n<msg><appmsg><title>{CANARY_TOKENS['file_grp']}</title><type>6</type>"
            "<appattach><totallen>25</totallen><fileext>pdf</fileext></appattach>"
            f"<md5>{file_grp_md5}</md5></appmsg></msg>"
        )
        _insert_msg(
            mdb, t_vgrp, local_id=6, server_id=hidden_grp_file_svrid, local_type=49,
            sender_id=5, create_time=base_ts + 350, content=grp_file_xml,
        )
        # 7. Hidden member sends a voice message in visible group
        _insert_msg(
            mdb, t_vgrp, local_id=7, server_id=hidden_grp_voice_svrid, local_type=34,
            sender_id=5, create_time=base_ts + 360,
            content=f'{HIDDEN_MEMBER}:\n<msg><voicemsg voicelength="3100" /></msg>',
        )
        # 8. Hidden member sends an image in visible group
        _insert_msg(
            mdb, t_vgrp, local_id=8, server_id=hidden_grp_img_svrid, local_type=3,
            sender_id=5, create_time=base_ts + 370,
            content=f'{HIDDEN_MEMBER}:\n<msg><img length="20" md5="{img_grp_md5}" /></msg>',
        )
        # 9. Visible Alice sends a merged forward (app_type=19) containing hidden member inner item
        merged_record_xml = (
            "&lt;recordinfo&gt;&lt;title&gt;Project Sync Forward&lt;/title&gt;"
            "&lt;datalist&gt;"
            "&lt;dataitem datatype=&quot;1&quot;&gt;"
            f"&lt;sourcename&gt;{CANARY_TOKENS['remark_member']}&lt;/sourcename&gt;"
            "&lt;sourcetime&gt;2026-12-26 10:00:00&lt;/sourcetime&gt;"
            f"&lt;datadesc&gt;{CANARY_TOKENS['merged_inner']}&lt;/datadesc&gt;"
            "&lt;/dataitem&gt;"
            "&lt;/datalist&gt;&lt;/recordinfo&gt;"
        )
        merged_xml = (
            f"{VISIBLE_USER}:\n<msg><appmsg><title>Project Sync Forward</title>"
            f"<des>{CANARY_TOKENS['remark_member']}: {CANARY_TOKENS['merged_inner']}</des>"
            "<type>19</type>"
            f"<recorditem>{merged_record_xml}</recorditem>"
            "</appmsg></msg>"
        )
        _insert_msg(
            mdb, t_vgrp, local_id=9, server_id=30009, local_type=49,
            sender_id=2, create_time=base_ts + 380, content=merged_xml,
        )
        # 10. Hidden member call in visible group
        _insert_msg(
            mdb, t_vgrp, local_id=10, server_id=30010, local_type=50,
            sender_id=5, create_time=base_ts + 390,
            content=f"{HIDDEN_MEMBER}:\n<voipmsg><voipbubblemsg><msg>通话时长 00:45 {CANARY_TOKENS['call_grp']}</msg><room_type>1</room_type></voipbubblemsg></voipmsg>",
        )
        # 11. Revoke tip for hidden member's recalled message in visible group
        _insert_msg(
            mdb, t_vgrp, local_id=11, server_id=30011, local_type=10002,
            sender_id=5, create_time=base_ts + 400,
            content=f'{HIDDEN_MEMBER}:\n<sysmsg type="revokemsg"><revokemsg><newmsgid>30099</newmsgid><replacemsg>撤回了一条消息</replacemsg></revokemsg></sysmsg>',
        )
        # 12. Last message by hidden member (matches session summary) — latest timestamp so stats.to shifts
        _insert_msg(
            mdb, t_vgrp, local_id=12, server_id=30012, local_type=1,
            sender_id=5, create_time=base_ts + 500,
            content=f"{HIDDEN_MEMBER}:\n{CANARY_TOKENS['session_summary_grp']}",
        )

        # Placeholder group (for known issue #4: sessions placeholder search)
        t_ph = _create_msg_table(mdb, PLACEHOLDER_GROUP)
        _insert_msg(
            mdb, t_ph, local_id=1, server_id=35001, local_type=1,
            sender_id=2, create_time=base_ts + 420,
            content=f"{VISIBLE_USER}:\nPlaceholder room visible message",
        )
        _insert_msg(
            mdb, t_ph, local_id=2, server_id=35002, local_type=1,
            sender_id=5, create_time=base_ts + 450,
            content=f"{HIDDEN_MEMBER}:\n测试[已隐藏]占位词",
        )

        # Hidden group (secret_room@chatroom)
        t_hgrp = _create_msg_table(mdb, HIDDEN_GROUP)
        _insert_msg(
            mdb, t_hgrp, local_id=1, server_id=40001, local_type=1,
            sender_id=3, create_time=base_ts + 400,
            content=f"{HIDDEN_USER}:\n{CANARY_TOKENS['group_msg_hidden_room']}",
        )

    # ------------------------------------------------------------------
    # 4. favorite/favorite.db (visible, top-level hidden, nested hidden, tag, Name2Id conflict)
    # ------------------------------------------------------------------
    with closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
        fdb.execute(
            """
            CREATE TABLE fav_db_item(
                local_id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER,
                type INTEGER,
                update_time INTEGER,
                content TEXT,
                source_id TEXT,
                fromusr TEXT,
                fromusr_id INTEGER,
                realchatname TEXT,
                realchatname_id INTEGER,
                star INTEGER
            )
            """
        )
        fdb.execute("CREATE TABLE fav_tag_db_item(local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, name TEXT, seq INTEGER)")
        fdb.execute("CREATE TABLE fav_bind_tag_db_item(tag_local_id INTEGER, tag_server_id INTEGER, fav_local_id INTEGER, fav_server_id INTEGER, op_code INTEGER)")
        fdb.execute("CREATE TABLE Name2Id(user_name TEXT)")
        fdb.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (VISIBLE_USER,))
        fdb.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, ?)", (HIDDEN_USER,))

        # 1. Visible favorite from Alice
        fdb.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, fromusr_id, realchatname, realchatname_id, star) VALUES (1, 9001, 18, ?, ?, 'src1', ?, 1, '', NULL, 0)",
            (
                base_ts + 100,
                "<favitem type='18'><title>Visible Alice Note</title><desc>Visible favorite body</desc><taglist><tag>public_tag</tag></taglist></favitem>",
                VISIBLE_USER,
            ),
        )
        # 2. Top-level hidden favorite from HIDDEN_USER
        fdb.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, fromusr_id, realchatname, realchatname_id, star) VALUES (2, 9002, 1, ?, ?, 'src2', ?, 2, '', NULL, 0)",
            (
                base_ts + 110,
                f"<favitem type='1'><title>{CANARY_TOKENS['fav_top']}</title><desc>{CANARY_TOKENS['fav_top']}</desc></favitem>",
                HIDDEN_USER,
            ),
        )
        # 3. Nested hidden item inside a visible favorite (top-level fromusr=VISIBLE_USER)
        nested_fav_xml = (
            "<favitem type='17'><title>Visible Chat Record Wrapper</title>"
            "<datalist>"
            "<dataitem datatype='1'>"
            "<datatitle>Visible Item</datatitle><datadesc>Alice note</datadesc>"
            "</dataitem>"
            "<dataitem datatype='1'>"
            f"<datatitle>{CANARY_TOKENS['remark_member']}</datatitle>"
            f"<datadesc>{CANARY_TOKENS['fav_nested']}</datadesc>"
            f"<sourcename>{CANARY_TOKENS['remark_member']}</sourcename>"
            f"<fromusr>{HIDDEN_MEMBER}</fromusr>"
            "</dataitem>"
            "</datalist></favitem>"
        )
        fdb.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, fromusr_id, realchatname, realchatname_id, star) VALUES (3, 9003, 17, ?, ?, 'src3', ?, 1, ?, NULL, 0)",
            (base_ts + 120, nested_fav_xml, VISIBLE_USER, VISIBLE_GROUP),
        )
        # 4. Tag-hidden user favorite with unique fav tag
        fdb.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, fromusr_id, realchatname, realchatname_id, star) VALUES (4, 9004, 1, ?, ?, 'src4', ?, NULL, '', NULL, 0)",
            (
                base_ts + 130,
                f"<favitem type='1'><title>Tagged Secret Note</title><desc>Tag hidden body</desc><taglist><tag>{CANARY_TOKENS['fav_tag']}</tag></taglist></favitem>",
                HIDDEN_TAG_USER,
            ),
        )
        fdb.execute("INSERT INTO fav_tag_db_item(local_id, server_id, name, seq) VALUES (1, 101, ?, 1)", (CANARY_TOKENS["fav_tag"],))
        fdb.execute("INSERT INTO fav_bind_tag_db_item VALUES (1, 101, 4, 9004, 1)")
        # 5. Name2Id vs XML conflict (Known #3): fromusr_id=1 & realchatname_id=1 (VISIBLE_USER)
        # while XML <fromusr> and <realchatname> point to HIDDEN_USER
        conflict_xml = (
            f"<favitem type='1'><title>{CANARY_TOKENS['fav_n2i_conflict']}</title>"
            f"<desc>{CANARY_TOKENS['fav_n2i_conflict']}</desc>"
            f"<source><fromusr>{HIDDEN_USER}</fromusr><realchatname>{HIDDEN_USER}</realchatname></source>"
            "</favitem>"
        )
        fdb.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, fromusr_id, realchatname, realchatname_id, star) VALUES (5, 9005, 1, ?, ?, 'src5', '', 1, '', 1, 0)",
            (base_ts + 140, conflict_xml),
        )
        # 6. Name2Id-only hidden favorite inside visible group (tests social/local.py missing name_id_map)
        n2i_only_xml = (
            f"<favitem type='1'><title>{CANARY_TOKENS['fav_n2i_only']}</title>"
            f"<desc>{CANARY_TOKENS['fav_n2i_only']}</desc></favitem>"
        )
        fdb.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, fromusr_id, realchatname, realchatname_id, star) VALUES (6, 9006, 1, ?, ?, 'src6', '', 2, ?, NULL, 0)",
            (base_ts + 145, n2i_only_xml, VISIBLE_GROUP),
        )

    # ------------------------------------------------------------------
    # 5. sns/sns.db + synthetic Moments cache files
    # ------------------------------------------------------------------
    visible_post_tid = 8001
    finder_post_tid = 8002
    hidden_post_tid = 8003
    hidden_tag_post_tid = 8004

    vis_img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIFvisible-moments-img\xff\xd9"
    hid_img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIFhidden-moments-img\xff\xd9"
    vis_img_md5 = hashlib.md5(vis_img_bytes).hexdigest()
    hid_img_md5 = hashlib.md5(hid_img_bytes).hexdigest()

    vis_comments = (
        "<user_comment>"
        "<comment_id>1</comment_id><comment_64id>1</comment_64id>"
        f"<username>{HIDDEN_MEMBER}</username><nickname>{CANARY_TOKENS['remark_member']}</nickname>"
        f"<content>{CANARY_TOKENS['moment_comment']}</content>"
        f"<create_time>{base_ts + 210}</create_time><b_deleted>0</b_deleted>"
        "</user_comment>"
        "<user_comment>"
        "<comment_id>2</comment_id><comment_64id>2</comment_64id>"
        f"<username>{VISIBLE_USER}</username><nickname>AliceVisible</nickname>"
        "<content>Visible reply on moments</content>"
        f"<create_time>{base_ts + 220}</create_time><b_deleted>0</b_deleted>"
        f"<ref_username>{HIDDEN_USER}</ref_username><ref_comment_64id>1</ref_comment_64id>"
        "</user_comment>"
        "<user_comment>"
        "<comment_id>3</comment_id><comment_64id>3</comment_64id>"
        f"<username>{VISIBLE_USER}</username><nickname>AliceVisible</nickname>"
        "<content>Second reply targeting hidden remark</content>"
        f"<create_time>{base_ts + 225}</create_time><b_deleted>0</b_deleted>"
        f"<ref_username>{CANARY_TOKENS['moment_reply_target']}</ref_username><ref_comment_64id>0</ref_comment_64id>"
        "</user_comment>"
    )
    vis_likes = (
        "<user_comment>"
        f"<username>{HIDDEN_MEMBER}</username><nickname>{CANARY_TOKENS['moment_like']}</nickname>"
        f"<create_time>{base_ts + 205}</create_time><b_deleted>0</b_deleted>"
        "</user_comment>"
        "<user_comment>"
        f"<username>{VISIBLE_USER}</username><nickname>AliceVisible</nickname>"
        f"<create_time>{base_ts + 206}</create_time><b_deleted>0</b_deleted>"
        "</user_comment>"
    )
    finder_xml = (
        "<finderFeed>"
        f"<username>{HIDDEN_USER}</username>"
        f"<nickname>{CANARY_TOKENS['finder_author']}</nickname>"
        f"<desc>{CANARY_TOKENS['finder_desc']}</desc>"
        "</finderFeed>"
    )

    with closing(sqlite3.connect(dec / "sns" / "sns.db")) as snsdb, snsdb:
        snsdb.execute(
            "CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)"
        )
        snsdb.execute(
            "INSERT INTO SnsTimeLine VALUES (?, ?, ?, '')",
            (
                visible_post_tid,
                VISIBLE_USER,
                _sns_xml(
                    post_id=str(visible_post_tid),
                    username=VISIBLE_USER,
                    nickname="AliceVisible",
                    create_time=base_ts + 200,
                    text="Visible Alice moments text",
                    media_id="media_vis_1",
                    media_md5=vis_img_md5,
                    comments_xml=vis_comments,
                    likes_xml=vis_likes,
                ),
            ),
        )
        snsdb.execute(
            "INSERT INTO SnsTimeLine VALUES (?, ?, ?, '')",
            (
                finder_post_tid,
                VISIBLE_USER,
                _sns_xml(
                    post_id=str(finder_post_tid),
                    username=VISIBLE_USER,
                    nickname="AliceVisible",
                    create_time=base_ts + 230,
                    text="Visible post sharing finder video",
                    content_type=28,
                    finder_xml=finder_xml,
                ),
            ),
        )
        snsdb.execute(
            "INSERT INTO SnsTimeLine VALUES (?, ?, ?, '')",
            (
                hidden_post_tid,
                HIDDEN_USER,
                _sns_xml(
                    post_id=str(hidden_post_tid),
                    username=HIDDEN_USER,
                    nickname=CANARY_TOKENS["nick_user"],
                    create_time=base_ts + 240,
                    text=CANARY_TOKENS["moment_post_user"],
                    media_id="media_hid_1",
                    media_md5=hid_img_md5,
                ),
            ),
        )
        snsdb.execute(
            "INSERT INTO SnsTimeLine VALUES (?, ?, ?, '')",
            (
                hidden_tag_post_tid,
                HIDDEN_TAG_USER,
                _sns_xml(
                    post_id=str(hidden_tag_post_tid),
                    username=HIDDEN_TAG_USER,
                    nickname=CANARY_TOKENS["nick_tag"],
                    create_time=base_ts + 250,
                    text=CANARY_TOKENS["moment_post_tag"],
                ),
            ),
        )

    # solitaire/solitaire.db + general/general.db
    with closing(sqlite3.connect(dec / "solitaire" / "solitaire.db")) as soldb, soldb:
        for room, body in (
            (VISIBLE_GROUP, f"1. {CANARY_TOKENS['nick_member']} {CANARY_TOKENS['signup_grp']}"),
            (HIDDEN_GROUP, f"1. AliceVisible {CANARY_TOKENS['signup_hidden_room']}"),
            (PLACEHOLDER_GROUP, f"1. AliceVisible {VISIBLE_SIGNUP_TEXT}"),
        ):
            table = f"Solitaire_{hashlib.md5(room.encode()).hexdigest()}"
            soldb.execute(f'CREATE TABLE "{table}"(content TEXT, active_time INTEGER)')
            soldb.execute(f'INSERT INTO "{table}" VALUES (?, ?)', (body, base_ts))
    with closing(sqlite3.connect(dec / "general" / "general.db")) as gendb, gendb:
        gendb.execute(
            "CREATE TABLE FMessageTable(user_name_ TEXT, type_ INT, timestamp_ INT, content_ TEXT, is_sender_ INT)"
        )
        gendb.executemany(
            "INSERT INTO FMessageTable VALUES (?, 37, ?, ?, 0)",
            ((HIDDEN_USER, base_ts, CANARY_TOKENS["friend_request"]), (VISIBLE_USER, base_ts, VISIBLE_REQUEST_TEXT)),
        )

    # Cached Moments images in Sns/Img and business/sns/bkg
    # Note: Sns/Img/<hex2>/<hex30> matches WeChat's layout. Also include a visible image
    # named by URL hash (not media.md5) to test Known #6 cache image attribution!
    vis_img_dir = container / "cache" / "2026-12" / "Sns" / "Img" / vis_img_md5[:2]
    hid_img_dir = container / "cache" / "2026-12" / "Sns" / "Img" / hid_img_md5[:2]
    bkg_dir = container / "business" / "sns" / "bkg"
    for d in (vis_img_dir, hid_img_dir, bkg_dir):
        d.mkdir(parents=True, exist_ok=True)
    (vis_img_dir / vis_img_md5[2:]).write_bytes(vis_img_bytes)
    (hid_img_dir / hid_img_md5[2:]).write_bytes(hid_img_bytes)
    # Cover images named by md5(username)
    visible_bkg_name = f"{hashlib.md5(VISIBLE_USER.encode()).hexdigest()}.jpg"
    hidden_bkg_name = f"{hashlib.md5(HIDDEN_USER.encode()).hexdigest()}.jpg"
    (bkg_dir / visible_bkg_name).write_bytes(b"\xff\xd8\xff\xe0visible-bkg\xff\xd9")
    (bkg_dir / hidden_bkg_name).write_bytes(b"\xff\xd8\xff\xe0hidden-bkg\xff\xd9")

    # ------------------------------------------------------------------
    # 6. recall-archive.sqlite
    # ------------------------------------------------------------------
    recall_archive = RecallArchive(dec, create_if_missing=True)
    with closing(sqlite3.connect(recall_archive.archive_path)) as rdb, rdb:
        rdb.execute(
            "INSERT INTO recalls(server_id, session, sender, content, recalled_at, source, media_path, sender_wxid) VALUES (?, ?, ?, ?, ?, 'tip', NULL, ?)",
            (10099, VISIBLE_USER, "AliceRemark", "Visible Alice recalled note", base_ts + 210, VISIBLE_USER),
        )
        rdb.execute(
            "INSERT INTO recalls(server_id, session, sender, content, recalled_at, source, media_path, sender_wxid) VALUES (?, ?, ?, ?, ?, 'tip', NULL, ?)",
            (20099, CANARY_TOKENS["remark_user"], CANARY_TOKENS["remark_user"], CANARY_TOKENS["recall_dm"], base_ts + 220, HIDDEN_USER),
        )
        rdb.execute(
            "INSERT INTO recalls(server_id, session, sender, content, recalled_at, source, media_path, sender_wxid) VALUES (?, ?, ?, ?, ?, 'tip', NULL, ?)",
            (30099, VISIBLE_GROUP, CANARY_TOKENS["remark_member"], CANARY_TOKENS["recall_grp"], base_ts + 230, HIDDEN_MEMBER),
        )

    # ------------------------------------------------------------------
    # 7. multimodal-index.sqlite (chats, favorites, voice, image_ocr, files)
    # ------------------------------------------------------------------
    mm = MultimodalIndex(dec)
    with HistoryReader(dec) as init_reader:
        mm.index_chats(init_reader)
        mm.index_favorites(FavoritesReader(dec, reader=init_reader))
    mm.upsert_media_entry(
        doc_key="voice:vis:1",
        source_kind="voice",
        session=VISIBLE_USER,
        source_id="10010",
        title="Visible voice",
        text="Visible voice transcript text",
        created_at=base_ts + 110,
        backend="synthetic",
        metadata={"sender_wxid": VISIBLE_USER, "sender": "AliceRemark"},
    )
    mm.upsert_media_entry(
        doc_key="voice:hid_dm:20004",
        source_kind="voice",
        session=HIDDEN_USER,
        source_id="20004",
        title="Hidden DM voice",
        text=CANARY_TOKENS["voice_dm"],
        created_at=base_ts + 160,
        backend="synthetic",
        metadata={"sender_wxid": HIDDEN_USER, "sender": CANARY_TOKENS["remark_user"]},
    )
    mm.upsert_media_entry(
        doc_key="voice:hid_grp:30007",
        source_kind="voice",
        session=VISIBLE_GROUP,
        source_id=str(hidden_grp_voice_svrid),
        title="Hidden group voice",
        text=CANARY_TOKENS["voice_grp"],
        created_at=base_ts + 360,
        backend="synthetic",
        metadata={"sender_wxid": HIDDEN_MEMBER, "sender": CANARY_TOKENS["remark_member"]},
    )
    mm.upsert_media_entry(
        doc_key="ocr:hid_dm:20005",
        source_kind="image_ocr",
        session=HIDDEN_USER,
        source_id="20005",
        title="Hidden DM image",
        text=CANARY_TOKENS["ocr_dm"],
        created_at=base_ts + 170,
        backend="synthetic",
        metadata={"sender_wxid": HIDDEN_USER, "sender": CANARY_TOKENS["remark_user"]},
    )
    mm.upsert_media_entry(
        doc_key="ocr:hid_grp:30008",
        source_kind="image_ocr",
        session=VISIBLE_GROUP,
        source_id=str(hidden_grp_img_svrid),
        title="Hidden group image",
        text=CANARY_TOKENS["ocr_grp"],
        created_at=base_ts + 370,
        backend="synthetic",
        metadata={"sender_wxid": HIDDEN_MEMBER, "sender": CANARY_TOKENS["remark_member"]},
    )
    mm.upsert_media_entry(
        doc_key="file:hid_grp:30006",
        source_kind="file",
        session=VISIBLE_GROUP,
        source_id=str(hidden_grp_file_svrid),
        title=CANARY_TOKENS["file_grp"],
        text=CANARY_TOKENS["mm_file"],
        created_at=base_ts + 350,
        backend="synthetic",
        metadata={"sender_wxid": HIDDEN_MEMBER, "sender": CANARY_TOKENS["remark_member"]},
    )

    # ------------------------------------------------------------------
    # 8. imported/imported.sqlite (via real import_forward_zip)
    # ------------------------------------------------------------------
    imported_dir = runtime_dir / "imported"
    imported_dir.mkdir(parents=True, exist_ok=True)
    imported_db_path = imported_dir / "imported.sqlite"
    imported_media_dir = imported_dir / "media"
    zips_dir = root / "zips"
    zips_dir.mkdir(exist_ok=True)

    vis_zip = zips_dir / "visible_alice.zip"
    with zipfile.ZipFile(vis_zip, "w") as zf:
        zf.writestr(
            "AliceRemark.txt",
            "与 AliceRemark 的聊天记录\n2026-12-26 09:00:00 AliceRemark: Visible imported chat message\n",
        )
    hid_dm_zip = zips_dir / "hidden_user.zip"
    with zipfile.ZipFile(hid_dm_zip, "w") as zf:
        zf.writestr(
            f"{CANARY_TOKENS['remark_user']}.txt",
            f"与 {CANARY_TOKENS['remark_user']} 的聊天记录\n"
            f"2026-12-26 09:05:00 {CANARY_TOKENS['remark_user']}: {CANARY_TOKENS['imported_dm']}\n",
        )
    mix_grp_zip = zips_dir / "visible_team_room.zip"
    with zipfile.ZipFile(mix_grp_zip, "w") as zf:
        zf.writestr(
            "VisibleTeamRoom.txt",
            "群聊: VisibleTeamRoom\n"
            "2026-12-26 09:10:00 AliceRemark: Visible group imported note\n"
            f"2026-12-26 09:11:00 {CANARY_TOKENS['remark_member']}: {CANARY_TOKENS['imported_grp']}\n",
        )
    for zp in (vis_zip, hid_dm_zip, mix_grp_zip):
        import_forward_zip(zp, imported_db_path, media_dir=imported_media_dir)

    # ------------------------------------------------------------------
    # 9. events.sqlite (EventJournal)
    # ------------------------------------------------------------------
    journal = EventJournal(runtime_dir / "events.sqlite")
    journal.append("message", VISIBLE_GROUP, {"content": VISIBLE_GRP_TEXT}, sender_id=VISIBLE_USER, msg_id=visible_grp_msg_svrid)
    journal.append("message", VISIBLE_GROUP, {"content": CANARY_TOKENS["event_grp"]}, sender_id=HIDDEN_MEMBER, msg_id=hidden_grp_msg_svrid)
    journal.append("message", HIDDEN_GROUP, {"content": CANARY_TOKENS["event_hidden_room"]}, sender_id=HIDDEN_USER, msg_id=40001)

    # ------------------------------------------------------------------
    # 10. Configs (baseline & hidden)
    # ------------------------------------------------------------------
    common_cfg = dict(
        db_dir=dec,
        wechat_base_dir=container,
        keys_file=root / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=decoded_image_dir,
        runtime_dir=runtime_dir,
        media_export_dir=media_export_dir,
        wxid=SELF_WXID,
    )
    baseline_config = Config(**common_cfg)
    hidden_config = Config(
        **common_cfg,
        excluded_contacts=[HIDDEN_USER, HIDDEN_MEMBER, HIDDEN_REPLY_USER],
        excluded_groups=[HIDDEN_GROUP],
        excluded_tags=[HIDDEN_TAG_NAME],
    )
    baseline_config_path = root / "config_baseline.json"
    hidden_config_path = root / "config_hidden.json"
    baseline_config_path.write_text(json.dumps(baseline_config.to_dict(), ensure_ascii=False), encoding="utf-8")
    hidden_config_path.write_text(json.dumps(hidden_config.to_dict(), ensure_ascii=False), encoding="utf-8")

    return PrivacyCorpus(
        root=root,
        decrypted_dir=dec,
        container_dir=container,
        runtime_dir=runtime_dir,
        media_export_dir=media_export_dir,
        decoded_image_dir=decoded_image_dir,
        baseline_config_path=baseline_config_path,
        hidden_config_path=hidden_config_path,
        baseline_config=baseline_config,
        hidden_config=hidden_config,
        recall_archive=recall_archive,
        journal=journal,
        imported_db_path=imported_db_path,
        base_ts=base_ts,
        visible_post_tid=visible_post_tid,
        visible_post_id=str(visible_post_tid),
        finder_post_tid=finder_post_tid,
        hidden_post_tid=hidden_post_tid,
        hidden_tag_post_tid=hidden_tag_post_tid,
        hidden_grp_file_svrid=hidden_grp_file_svrid,
        hidden_grp_msg_svrid=hidden_grp_msg_svrid,
        hidden_grp_voice_svrid=hidden_grp_voice_svrid,
        hidden_grp_img_svrid=hidden_grp_img_svrid,
        visible_grp_msg_svrid=visible_grp_msg_svrid,
        visible_dm_msg_svrid=visible_dm_msg_svrid,
        hidden_dm_file_svrid=hidden_dm_file_svrid,
        hidden_cache_img_name=f"{hid_img_md5}.jpg",
        visible_cache_img_name=f"{vis_img_md5}.jpg",
        hidden_bkg_name=hidden_bkg_name,
        visible_bkg_name=visible_bkg_name,
        zip_for_import_path=vis_zip,
    )


def build_registered_profile(corpus: PrivacyCorpus, profile_dir: Path) -> Profile:
    """Create a registered local-snapshot Profile bound to *corpus.decrypted_dir*."""
    conversations = [
        SELF_WXID,
        VISIBLE_USER,
        HIDDEN_USER,
        HIDDEN_TAG_USER,
        HIDDEN_MEMBER,
        HIDDEN_REPLY_USER,
        VISIBLE_GROUP,
        HIDDEN_GROUP,
        PLACEHOLDER_GROUP,
    ]
    owner = initialize_registered(profile_dir, SELF_WXID, "test-v1")
    owner.update(
        enabled=True,
        grants=["read", "events", "media"],
        conversations=conversations,
    )
    now = int(time.time())
    instance_doc = {
        "version": 1,
        "instances": [
            {
                "account": owner.account,
                "id": "synth-alpha",
                "build": "test-v1",
                "generation": 1,
                "observed_at": now,
                "connected": True,
                "logged_in": True,
                "enabled": True,
                "grants": ["read", "events", "media"],
                "conversations": [
                    {"id": cid, "head": 1, "events": [{"seq": 1, "kind": "messages_changed"}]}
                    for cid in conversations
                ],
            }
        ],
    }
    write_json(owner.root / "instances.json", instance_doc, replace=True)
    snap_dec = owner.root / "snapshot" / "decrypted"
    if snap_dec.exists():
        shutil.rmtree(snap_dec)
    shutil.copytree(corpus.decrypted_dir, snap_dec)
    for root_dir, dirs, files in os.walk(owner.root / "snapshot"):
        os.chmod(root_dir, 0o700)
        for fname in files:
            os.chmod(Path(root_dir) / fname, 0o600)
    write_json(snap_dec / "binding.json", {"account": owner.account}, replace=True)
    return owner
