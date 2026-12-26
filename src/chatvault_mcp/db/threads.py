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

"""Group reply-thread reconstruction (<refermsg> union-find + time-gap) and noise filtering."""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
import unicodedata

from chatvault_mcp.db.message_format import (
    extract_app_type,
    extract_reply_to_server_id,
    format_message_for_agent,
    normalize_server_id_str,
    strip_group_sender_prefix,
)

# Conservative allowlist of short, low-signal acknowledgement tokens (casefolded NFKC).
_TRIVIAL_ACK_TOKENS: frozenset[str] = frozenset(
    {
        # Symbolic / numeric / English acks
        "+1",
        "+2",
        "+10086",
        "1",
        "666",
        "ok",
        "okay",
        "okk",
        "k",
        "kk",
        "roger",
        "ack",
        "got it",
        "noted",
        "copy",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "tysm",
        "lgtm",
        "sgtm",
        "yep",
        "yup",
        "yes",
        "yeah",
        "nice",
        "cool",
        "great",
        "wow",
        "lol",
        "haha",
        "hahaha",
        "gg",
        # Chinese short acks
        "收到",
        "已收到",
        "收到谢谢",
        "好的",
        "好滴",
        "好哒",
        "好嘞",
        "好呀",
        "好哦",
        "好",
        "好的谢谢",
        "嗯",
        "嗯嗯",
        "嗯呐",
        "行",
        "行的",
        "可以",
        "没问题",
        "了解",
        "明白",
        "知道了",
        "知悉",
        "辛苦",
        "辛苦了",
        "谢谢",
        "感谢",
        "多谢",
        "谢谢老板",
        "谢谢大家",
        "哈哈",
        "哈哈哈",
        "哈哈哈哈",
        "呵呵",
        "棒",
        "赞",
        "厉害",
        "支持",
        "同意",
        "附议",
        "顶",
        "已阅",
        "恭喜",
        "恭喜恭喜",
        "欢迎",
        "欢迎欢迎",
        "鼓掌",
        "早",
        "早安",
        "晚安",
        "拜拜",
    }
)

# Common WeChat bracketed emoji tokens (1..3 consecutive tokens with no real prose).
_WECHAT_EMOJI_TOKEN_RE = re.compile(
    r"^(?:\[(?:强|弱|玫瑰|凋谢|握手|拥抱|抱拳|鼓掌|赞|OK|好的|加油|胜利|偷笑|呲牙|愉快|色|爱心|心碎|烟花|庆祝|咖啡|啤酒|太阳|月亮|合十|旺柴|破涕为笑|捂脸|机智|耶|666|发呆|微笑|撇嘴|流泪|害羞|闭嘴|睡|大哭|尴尬|发怒|调皮|惊讶|难过|抓狂|吐|白眼|傲慢|困|惊恐|憨笑|悠闲|咒骂|疑问|嘘|晕|衰|骷髅|敲打|再见|擦汗|抠鼻|坏笑|左哼哼|右哼哼|哈欠|鄙视|委屈|快哭了|阴险|亲亲|可怜|菜刀|西瓜|嘴唇|示爱|炸弹|便便|礼物|红包|發|福|转圈|磕头|跳跳|激动|献吻|社会社会|嘿哈|奸笑|皱眉|吃瓜|叹气|让我看看|裂开|苦涩|翻白眼|无语|失望|恐惧|脸红|汗|狗头|打call)\]\s*){1,3}$",
    re.IGNORECASE,
)

# Pure unicode emoji / reaction bursts (1..4 emoji characters, optional variation selectors / skin tones / ZWJ).
_PURE_EMOJI_RE = re.compile(
    r"^(?:[\U0001F300-\U0001FAFF\U00002600-\U000027BF\u200d\ufe0f\U0001F3FB-\U0001F3FF]\s*){1,8}$"
)

_TRAILING_ACK_PUNCT = " \t\r\n!！。.~～,，、·"


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _base_msg_type(msg: Mapping[str, Any]) -> int:
    raw = _safe_int(msg.get("type"), 0)
    return raw & 0xFFFFFFFF if raw > 0xFFFFFFFF else raw


def _is_trivial_ack_text(raw_content: Any, *, sender_wxid: Optional[str] = None) -> bool:
    """Return True only when plain text is an unambiguous trivial acknowledgement or reaction."""
    if not isinstance(raw_content, str):
        return False
    body = strip_group_sender_prefix(raw_content, sender_wxid=sender_wxid).strip()
    if not body:
        return False
    # Never drop questions, mentions, links, or multi-line messages.
    if "\n" in body or "?" in body or "？" in body or "@" in body:
        return False
    low_body = body.lower()
    if "http://" in low_body or "https://" in low_body:
        return False

    if _WECHAT_EMOJI_TOKEN_RE.fullmatch(body):
        return True
    if _PURE_EMOJI_RE.fullmatch(body):
        return True

    norm = unicodedata.normalize("NFKC", body).strip(_TRAILING_ACK_PUNCT)
    norm = " ".join(norm.split()).casefold()
    if not norm or len(norm) > 16:
        return False
    return norm in _TRIVIAL_ACK_TOKENS


def classify_noise_reason(
    msg: Mapping[str, Any],
    *,
    include_acks: bool = True,
) -> Optional[str]:
    """Return a noise reason string if *msg* is low-signal noise, else ``None``.

    Conservative by design: never flags restored recalls, media attachments (images,
    files, voice, video, links), quoted replies, or substantive text messages.
    """
    if not isinstance(msg, Mapping):
        return None
    if msg.get("restored_from_recall"):
        return None

    base_type = _base_msg_type(msg)
    kind = str(msg.get("content_kind") or "").strip().lower()
    sender_wxid = str(msg.get("sender_wxid") or "").strip() or None

    if base_type == 47 or kind == "sticker":
        return "sticker"

    if base_type in (10000, 10002) or kind in ("system", "revoke"):
        return "system_notice"

    if kind == "transfer_or_red_packet":
        return "red_packet_or_transfer"

    if base_type == 49:
        sub_type = _safe_int(msg.get("sub_type"), 0)
        app_type = extract_app_type(
            msg.get("content"), sub_type=sub_type, sender_wxid=sender_wxid
        )
        if app_type == 8:
            return "sticker"
        if app_type in (2000, 2001):
            return "red_packet_or_transfer"
        return None

    if include_acks and base_type == 1:
        if msg.get("reply_to_server_id") or isinstance(msg.get("quoted"), Mapping):
            return None
        if _is_trivial_ack_text(msg.get("content"), sender_wxid=sender_wxid):
            return "trivial_ack"

    return None


def is_noise_message(
    msg: Mapping[str, Any],
    *,
    include_acks: bool = True,
) -> bool:
    """Return True if *msg* is classified as low-signal group noise."""
    return classify_noise_reason(msg, include_acks=include_acks) is not None


class _UnionFind:
    """Deterministic disjoint-set structure over string keys."""

    def __init__(self) -> None:
        self._parent: Dict[str, str] = {}

    def find(self, key: str) -> str:
        parent = self._parent.setdefault(key, key)
        if parent != key:
            root = self.find(parent)
            self._parent[key] = root
            return root
        return key

    def union(self, a: str, b: str) -> None:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return
        # Deterministic canonical representative (prefer external roots / lexicographically smaller).
        if ra < rb:
            self._parent[rb] = ra
        else:
            self._parent[ra] = rb


def _resolve_message_reply_to(msg: Mapping[str, Any]) -> Optional[str]:
    direct = normalize_server_id_str(msg.get("reply_to_server_id"))
    if direct:
        return direct
    quoted = msg.get("quoted")
    if isinstance(quoted, Mapping):
        q_sid = normalize_server_id_str(
            quoted.get("server_id_str") or quoted.get("server_id")
        )
        if q_sid:
            return q_sid
    sender_wxid = str(msg.get("sender_wxid") or "").strip() or None
    return extract_reply_to_server_id(msg.get("content"), sender_wxid=sender_wxid)


def _message_sort_key(msg: Mapping[str, Any], orig_idx: int) -> Tuple[int, int, str, int]:
    ts = _safe_int(msg.get("create_time") or msg.get("ts") or msg.get("timestamp"), 0)
    lid = _safe_int(msg.get("local_id"), 0)
    sid_str = normalize_server_id_str(msg.get("server_id_str") or msg.get("server_id")) or ""
    return (ts, lid, sid_str, orig_idx)


def _bounded_snippet(text: str, max_chars: int) -> str:
    collapsed = " ".join((text or "").split())
    if max_chars <= 0 or len(collapsed) <= max_chars:
        return collapsed
    return collapsed[:max_chars] + "…"


def _format_thread_message(
    msg: Mapping[str, Any],
    *,
    thread_id: str,
    reply_depth: int,
    server_id_str: Optional[str],
    reply_to_server_id: Optional[str],
    max_snippet_chars: int,
) -> Dict[str, Any]:
    base_type = _base_msg_type(msg)
    sub_type = _safe_int(msg.get("sub_type"), 0)
    sender_wxid = str(msg.get("sender_wxid") or "").strip()
    raw_content = msg.get("content")

    if msg.get("content_kind"):
        content_text = _bounded_snippet(str(raw_content or ""), max_snippet_chars)
        content_kind = str(msg.get("content_kind"))
    else:
        fmt = format_message_for_agent(
            raw_content,
            base_type,
            sub_type,
            sender_wxid=sender_wxid or None,
            shard=msg.get("shard"),
            max_chars=max(40, max_snippet_chars),
        )
        content_text = _bounded_snippet(fmt["text"], max_snippet_chars)
        content_kind = str(fmt.get("kind") or "text")

    out: Dict[str, Any] = {
        "local_id": msg.get("local_id"),
        "server_id": msg.get("server_id"),
        "server_id_str": server_id_str,
        "thread_id": thread_id,
        "reply_depth": reply_depth,
        "type": base_type,
        "type_name": msg.get("type_name"),
        "create_time": _safe_int(msg.get("create_time") or msg.get("ts"), 0),
        "time": msg.get("time"),
        "sender": str(msg.get("sender") or ""),
        "sender_wxid": sender_wxid,
        "content": content_text,
        "content_kind": content_kind,
    }
    if reply_to_server_id:
        out["reply_to_server_id"] = reply_to_server_id
    if isinstance(msg.get("quoted"), Mapping):
        out["quoted"] = dict(msg["quoted"])
    if msg.get("restored_from_recall"):
        out["restored_from_recall"] = True
    return out


def _deterministic_thread_id(session: str, root_key: str) -> str:
    digest = hashlib.sha256(f"{session}|{root_key}".encode("utf-8")).hexdigest()[:12]
    return f"thr_{digest}"


def reconstruct_threads(
    messages: Iterable[Mapping[str, Any]],
    *,
    session: str = "",
    exclude_noise: bool = False,
    include_acks: bool = True,
    time_gap_seconds: int = 300,
    limit: int = 50,
    max_messages_per_thread: int = 20,
    max_snippet_chars: int = 240,
    min_messages: int = 1,
    sort_by: str = "recency",
) -> Dict[str, Any]:
    """Reconstruct deterministic reply threads from already privacy-filtered messages.

    Callers MUST apply ``PrivacyPolicy`` filtering and quote scrubbing BEFORE calling
    this function so excluded senders never leak through ``participants``,
    ``root_server_id``, or preview snippets.
    """
    if sort_by not in ("recency", "activity"):
        raise ValueError(f"Invalid sort_by: {sort_by!r}; expected 'recency' or 'activity'")

    eff_limit = max(1, min(int(limit), 500))
    eff_per_thread = max(1, min(int(max_messages_per_thread), 200))
    eff_snippet = max(40, min(int(max_snippet_chars), 2000))
    eff_min_messages = max(1, int(min_messages))
    eff_time_gap = max(0, int(time_gap_seconds))

    raw_list = [m for m in messages if isinstance(m, Mapping)]
    scanned_count = len(raw_list)

    kept_msgs: List[Mapping[str, Any]] = []
    filtered_noise_count = 0
    for msg in raw_list:
        if exclude_noise and is_noise_message(msg, include_acks=include_acks):
            filtered_noise_count += 1
            continue
        kept_msgs.append(msg)

    # Chronological ascending sort for deterministic processing.
    indexed = sorted(
        enumerate(kept_msgs),
        key=lambda pair: _message_sort_key(pair[1], pair[0]),
    )
    ordered_msgs: List[Mapping[str, Any]] = [m for _, m in indexed]
    n = len(ordered_msgs)

    if n == 0:
        return {
            "session": session,
            "threads": [],
            "thread_count": 0,
            "total_threads": 0,
            "has_more": False,
            "scanned_messages": scanned_count,
            "kept_messages": 0,
            "filtered_noise_count": filtered_noise_count,
            "filtered_count": filtered_noise_count,
            "exclude_noise": bool(exclude_noise),
            "time_gap_seconds": eff_time_gap,
            "sort_by": sort_by,
        }

    # Normalize server IDs and reply links.
    server_ids: List[Optional[str]] = []
    reply_tos: List[Optional[str]] = []
    svrid_to_idx: Dict[str, int] = {}

    for idx, msg in enumerate(ordered_msgs):
        sid_str = normalize_server_id_str(msg.get("server_id_str") or msg.get("server_id"))
        server_ids.append(sid_str)
        if sid_str and sid_str not in svrid_to_idx:
            svrid_to_idx[sid_str] = idx
        reply_tos.append(_resolve_message_reply_to(msg))

    # Phase 1: Union-find across explicit <refermsg> links (including out-of-window parents).
    uf = _UnionFind()
    has_reply_edge: List[bool] = [False] * n
    for idx in range(n):
        uf.find(f"m:{idx}")

    for idx, parent_sid in enumerate(reply_tos):
        if not parent_sid:
            continue
        has_reply_edge[idx] = True
        parent_idx = svrid_to_idx.get(parent_sid)
        if parent_idx is not None:
            if parent_idx != idx:
                has_reply_edge[parent_idx] = True
                uf.union(f"m:{idx}", f"m:{parent_idx}")
        else:
            uf.union(f"m:{idx}", f"ext:{parent_sid}")

    # Group indices by Phase-1 component.
    p1_groups: Dict[str, List[int]] = {}
    for idx in range(n):
        rep = uf.find(f"m:{idx}")
        p1_groups.setdefault(rep, []).append(idx)

    # Identify explicit reply-chain clusters vs unquoted singletons.
    explicit_clusters: List[List[int]] = []
    unquoted_singletons: List[int] = []
    for members in p1_groups.values():
        if len(members) >= 2 or any(has_reply_edge[i] for i in members):
            explicit_clusters.append(sorted(members))
        else:
            unquoted_singletons.append(members[0])

    # Phase 2: Optional time-gap grouping for unquoted singletons only (never merges distinct reply chains).
    unquoted_singletons.sort()
    time_clusters: List[List[int]] = []
    if eff_time_gap > 0 and unquoted_singletons:
        cur_cluster: List[int] = [unquoted_singletons[0]]
        prev_ts = _safe_int(
            ordered_msgs[unquoted_singletons[0]].get("create_time")
            or ordered_msgs[unquoted_singletons[0]].get("ts"),
            0,
        )
        for idx in unquoted_singletons[1:]:
            ts = _safe_int(
                ordered_msgs[idx].get("create_time") or ordered_msgs[idx].get("ts"), 0
            )
            if prev_ts > 0 and ts > 0 and 0 <= (ts - prev_ts) <= eff_time_gap:
                cur_cluster.append(idx)
            else:
                time_clusters.append(cur_cluster)
                cur_cluster = [idx]
            prev_ts = ts
        time_clusters.append(cur_cluster)
    else:
        for idx in unquoted_singletons:
            time_clusters.append([idx])

    # Helper to compute cycle-safe reply depth and root provenance for a cluster.
    def _depth_and_ancestor(idx: int) -> Tuple[int, Optional[str], bool]:
        depth = 0
        cur_idx: Optional[int] = idx
        visited: set[int] = set()
        while cur_idx is not None and cur_idx not in visited:
            visited.add(cur_idx)
            p_sid = reply_tos[cur_idx]
            if not p_sid:
                return depth, server_ids[cur_idx], True
            if p_sid == server_ids[cur_idx]:
                return depth, server_ids[cur_idx], True
            depth += 1
            next_idx = svrid_to_idx.get(p_sid)
            if next_idx is None:
                return depth, p_sid, False
            cur_idx = next_idx
        # Cycle fallback: use earliest visited node as in-window root.
        earliest = min(visited) if visited else idx
        return depth, server_ids[earliest], True

    all_threads: List[Dict[str, Any]] = []

    def _build_thread(member_indices: Sequence[int], *, kind: str) -> Dict[str, Any]:
        sorted_members = sorted(member_indices)
        depths: Dict[int, int] = {}
        ext_roots: List[str] = []
        in_window_roots: List[int] = []

        for idx in sorted_members:
            d, anc_sid, in_win = _depth_and_ancestor(idx)
            depths[idx] = d
            if not in_win and anc_sid:
                if anc_sid not in ext_roots:
                    ext_roots.append(anc_sid)
            elif d == 0:
                in_window_roots.append(idx)

        if ext_roots and not in_window_roots:
            root_server_id: Optional[str] = ext_roots[0]
            root_in_window = False
            root_msg_idx: Optional[int] = None
        else:
            root_msg_idx = in_window_roots[0] if in_window_roots else sorted_members[0]
            root_server_id = server_ids[root_msg_idx]
            root_in_window = True

        first_msg = ordered_msgs[sorted_members[0]]
        last_msg = ordered_msgs[sorted_members[-1]]
        start_ts = _safe_int(first_msg.get("create_time") or first_msg.get("ts"), 0)
        end_ts = _safe_int(last_msg.get("create_time") or last_msg.get("ts"), 0)

        if root_server_id:
            root_key = f"svrid:{root_server_id}"
        else:
            root_key = f"local:{_safe_int(first_msg.get('local_id'), 0)}:{start_ts}"
        thread_id = _deterministic_thread_id(session, root_key)

        participants: List[str] = []
        seen_participants: set[str] = set()
        participant_wxids: List[str] = []
        seen_wxids: set[str] = set()
        for idx in sorted_members:
            m = ordered_msgs[idx]
            disp = str(m.get("sender") or "").strip()
            wxid = str(m.get("sender_wxid") or "").strip()
            label = disp or wxid
            if label and label not in seen_participants:
                seen_participants.add(label)
                participants.append(label)
            if wxid and wxid not in seen_wxids:
                seen_wxids.add(wxid)
                participant_wxids.append(wxid)

        max_reply_depth = max(depths.values(), default=0)

        # Preserve root message + most recent messages if truncated by max_messages_per_thread.
        truncated = len(sorted_members) > eff_per_thread
        if truncated:
            if eff_per_thread == 1:
                selected_indices = [sorted_members[-1]]
            else:
                selected_indices = [sorted_members[0], *sorted_members[-(eff_per_thread - 1) :]]
        else:
            selected_indices = list(sorted_members)

        formatted_msgs = [
            _format_thread_message(
                ordered_msgs[idx],
                thread_id=thread_id,
                reply_depth=depths[idx],
                server_id_str=server_ids[idx],
                reply_to_server_id=reply_tos[idx],
                max_snippet_chars=eff_snippet,
            )
            for idx in selected_indices
        ]

        # Build bounded root & latest previews (strictly from already privacy-scrubbed messages).
        if root_in_window and root_msg_idx is not None:
            if root_msg_idx == selected_indices[0]:
                root_preview = formatted_msgs[0]["content"]
            else:
                root_fmt = _format_thread_message(
                    ordered_msgs[root_msg_idx],
                    thread_id=thread_id,
                    reply_depth=0,
                    server_id_str=server_ids[root_msg_idx],
                    reply_to_server_id=reply_tos[root_msg_idx],
                    max_snippet_chars=eff_snippet,
                )
                root_preview = root_fmt["content"]
        else:
            # Out-of-window parent: borrow already-scrubbed quoted snippet if available.
            root_preview = ""
            for idx in sorted_members:
                q_obj = ordered_msgs[idx].get("quoted")
                if isinstance(q_obj, Mapping):
                    q_txt = str(q_obj.get("content") or "").strip()
                    if q_txt:
                        root_preview = _bounded_snippet(q_txt, eff_snippet)
                        break

        latest_preview = formatted_msgs[-1]["content"] if formatted_msgs else ""

        return {
            "thread_id": thread_id,
            "kind": kind,
            "root_server_id": root_server_id,
            "root_in_window": root_in_window,
            "participants": participants,
            "participant_wxids": participant_wxids,
            "message_count": len(sorted_members),
            "reply_depth": max_reply_depth,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "start_time": first_msg.get("time"),
            "end_time": last_msg.get("time"),
            "root_preview": root_preview,
            "latest_preview": latest_preview,
            "messages": formatted_msgs,
            "messages_truncated": truncated,
        }

    for cluster in explicit_clusters:
        if len(cluster) >= eff_min_messages:
            all_threads.append(_build_thread(cluster, kind="reply_chain"))
    for cluster in time_clusters:
        if len(cluster) >= eff_min_messages:
            all_threads.append(_build_thread(cluster, kind="time_window"))

    if sort_by == "activity":
        all_threads.sort(
            key=lambda t: (-int(t["message_count"]), -int(t["end_ts"]), str(t["thread_id"]))
        )
    else:
        all_threads.sort(
            key=lambda t: (-int(t["end_ts"]), -int(t["message_count"]), str(t["thread_id"]))
        )

    threads_page = all_threads[:eff_limit]
    return {
        "session": session,
        "threads": threads_page,
        "thread_count": len(threads_page),
        "total_threads": len(all_threads),
        "has_more": len(all_threads) > eff_limit,
        "scanned_messages": scanned_count,
        "kept_messages": n,
        "filtered_noise_count": filtered_noise_count,
        "filtered_count": filtered_noise_count,
        "exclude_noise": bool(exclude_noise),
        "time_gap_seconds": eff_time_gap,
        "sort_by": sort_by,
    }


def format_threads_text(payload: Mapping[str, Any]) -> str:
    """Format a reconstructed threads payload into readable CLI text."""
    sess = payload.get("session") or ""
    threads = payload.get("threads") or []
    lines = [
        f"Threads for {sess} "
        f"(showing {len(threads)}/{payload.get('total_threads', len(threads))}, "
        f"scanned={payload.get('scanned_messages', 0)}, "
        f"filtered_noise={payload.get('filtered_noise_count', 0)}):"
    ]
    if not threads:
        lines.append("  No threads found in the selected window.")
        return "\n".join(lines)

    for t in threads:
        tid = t.get("thread_id", "")
        kind = t.get("kind", "thread")
        root_sid = t.get("root_server_id") or "-"
        in_win = "" if t.get("root_in_window", True) else " [parent out-of-window]"
        parts = ", ".join(t.get("participants") or []) or "(unknown)"
        lines.append(
            f"\n[{tid}] ({kind}, msgs={t.get('message_count', 0)}, "
            f"depth={t.get('reply_depth', 0)}, root={root_sid}{in_win})"
        )
        lines.append(f"  participants: {parts}")
        lines.append(
            f"  window: {t.get('start_time') or t.get('start_ts')} .. "
            f"{t.get('end_time') or t.get('end_ts')}"
        )
        for m in t.get("messages") or []:
            indent = "  " * (1 + min(int(m.get("reply_depth") or 0), 4))
            sid = m.get("server_id_str") or m.get("server_id") or "-"
            reply_tag = f" -> #{m['reply_to_server_id']}" if m.get("reply_to_server_id") else ""
            lines.append(
                f"{indent}[#{sid}{reply_tag}] {m.get('sender')}: {m.get('content')}"
            )
    return "\n".join(lines)
