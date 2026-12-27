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

"""Regression tests for full-text/hybrid search edge cases and snippets."""
from __future__ import annotations

import contextlib
from pathlib import Path
import sqlite3
from typing import List

from chatvault_mcp.config import Config
import pytest

from chatvault_mcp.db.embeddings import LocalEmbeddingClient, rrf_fuse
from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.db.message_format import extract_match_snippet
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy_scope import favorite_to_index_hit


class _Emb:
    model = "audit-embed"

    def embed_texts(self, texts: List[str]) -> List[List[float]]:
        return [[1.0, 0.0] for _ in texts]


class _BadEmb:
    model = "audit-embed"

    def embed_texts(self, texts: List[str]) -> List[List[float]]:
        raise RuntimeError("boom /Users/mock/secret wxid_hidden123456")


def _seed_docs(idx: MultimodalIndex, docs: List[tuple[str, str, str, int]]) -> None:
    with contextlib.closing(idx._connect_rw()) as conn:
        for doc_key, title, text, created_at in docs:
            idx._upsert_entry(
                conn,
                doc_key=doc_key,
                source_kind="favorite",
                session="wxid_alice",
                source_id=doc_key,
                title=title,
                text=text,
                created_at=created_at,
                backend="test",
                metadata={},
            )
        conn.commit()


def test_multimodal_search_unicode_short_queries_operators_and_nul(tmp_path: Path) -> None:
    idx = MultimodalIndex(tmp_path)
    idx._ensure_schema()
    _seed_docs(
        idx,
        [
            ("d1", "ÉCOLE CAFÉ", "上海差旅报销发票", 10),
            ("d2", "a\x00abcd tail", "100% done_ok", 11),
            ("d3", 'foo OR bar ("x")', 'under_score "x"', 12),
        ],
    )

    def keys(query: str) -> set[str]:
        res = idx.search(query)
        assert res["available"] is True, res
        return {r["doc_key"] for r in res["results"]}

    assert keys("éc") == {"d1"}
    assert keys("ÉC") == {"d1"}
    assert keys("é") == {"d1"}
    assert keys("café") == {"d1"}
    assert keys("上海") == {"d1"}
    assert keys("上海差") == {"d1"}
    assert keys("100%") == {"d2"}
    assert keys("%") == {"d2"}
    assert keys("_") == {"d2", "d3"}
    assert keys("done_ok") == {"d2"}
    assert keys("OR") == {"d3"}
    assert keys("foo OR bar") == {"d3"}
    assert keys('"x"') == {"d3"}
    assert keys("\x00abc") == {"d2"}


def test_snippet_unicode_folding_and_whitespace_normalization() -> None:
    text = "İ" * 100 + " needle " + "z" * 100
    snippet = extract_match_snippet(text, "needle", radius=20)
    assert "needle" in snippet
    assert snippet.startswith("…") and snippet.endswith("…")

    multiline = extract_match_snippet("prefix foo\nbar suffix", "foo\nbar", radius=10)
    assert "foo bar" in multiline

    fav = {
        "local_id": 1,
        "title": "İ" * 100 + " needle",
        "text": "",
        "chat": "wxid_alice",
        "update_time": 1,
    }
    assert "needle" in favorite_to_index_hit(fav, "needle")["snippet"]


def test_rrf_fuse_deduplicates_ranks() -> None:
    deduped = dict(rrf_fuse(["a", "b"], ["b"]))
    duplicated = dict(rrf_fuse(["a", "a", "b"], ["b"]))
    assert duplicated["a"] == deduped["a"]
    assert duplicated["b"] == deduped["b"]

    sem_deduped = dict(rrf_fuse(["a"], ["b", "a"]))
    sem_duplicated = dict(rrf_fuse(["a"], ["b", "b", "a"]))
    assert sem_duplicated["a"] == sem_deduped["a"]


def test_multimodal_hybrid_pagination_fallback_and_error_redaction(tmp_path: Path) -> None:
    idx = MultimodalIndex(tmp_path)
    idx._ensure_schema()
    _seed_docs(
        idx,
        [
            (f"d{i:03}", f"needle {i}", f"body {i}", 1_700_000_000 + i)
            for i in range(120)
        ],
    )
    client = _Emb()
    assert idx.index_embeddings(client, force=True)["embedded"] == 120

    first = idx.search_hybrid("needle", client=client, mode="hybrid", limit=20)
    assert first["available"] is True and first["mode"] == "hybrid"
    assert first["total"] == 120
    assert len(first["results"]) == 20 and first["has_more"] is True

    seen: List[str] = []
    offset = 0
    while True:
        page = idx.search_hybrid("needle", client=client, mode="hybrid", limit=20, offset=offset)
        assert page["total"] == 120
        seen.extend(r["doc_key"] for r in page["results"])
        if not page["has_more"]:
            break
        offset += 20
    assert len(seen) == len(set(seen)) == 120
    tail = idx.search_hybrid("needle", client=client, mode="hybrid", limit=20, offset=130)
    assert tail["total"] == 120 and tail["results"] == [] and tail["has_more"] is False

    # Semantic failure falls back to lexical and redacts sensitive exception text.
    bad = idx.search_hybrid("needle", client=_BadEmb(), mode="hybrid", limit=5)
    assert bad["mode"] == "lexical" and bad["requested_mode"] == "hybrid"
    assert bad["fallback_reason"] == "embedding_request_failed"
    assert len(bad["results"]) == 5
    assert "wxid_hidden" not in str(bad) and "/Users/mock/secret" not in str(bad)

    with contextlib.closing(idx._connect_rw()) as conn, conn:
        conn.execute("DROP TABLE index_fts")
    partial = idx.search_hybrid("needle", client=client, mode="hybrid", limit=5)
    assert partial["available"] is True and partial["mode"] == "hybrid"
    assert partial["fallback_reason"] == "lexical_search_failed"
    assert partial["total"] == 120 and len(partial["results"]) == 5


def test_semantic_dimension_mismatch_falls_back_lexical(tmp_path: Path) -> None:
    idx = MultimodalIndex(tmp_path)
    idx._ensure_schema()
    _seed_docs(idx, [("d1", "needle title", "needle body", 10)])
    assert idx.index_embeddings(_Emb(), force=True)["embedded"] == 1

    class _WrongDim:
        model = "audit-embed"

        def embed_texts(self, texts: List[str]) -> List[List[float]]:
            return [[1.0, 0.0, 0.0] for _ in texts]

    sem = idx.search_semantic("needle", _WrongDim())
    assert sem["available"] is False
    assert sem["fallback_reason"] == "embedding_dim_mismatch"

    hybrid = idx.search_hybrid("needle", client=_WrongDim(), mode="hybrid", limit=5)
    assert hybrid["mode"] == "lexical" and hybrid["requested_mode"] == "hybrid"
    assert hybrid["fallback_reason"] == "embedding_dim_mismatch"
    assert [r["doc_key"] for r in hybrid["results"]] == ["d1"]


def test_embedding_indexing_advances_and_refreshes_changed_text(tmp_path: Path) -> None:
    idx = MultimodalIndex(tmp_path)
    idx._ensure_schema()
    _seed_docs(
        idx,
        [(f"d{i}", f"doc {i}", f"body {i}", i) for i in range(1, 6)],
    )

    class _Emb:
        model = "embed-progress"

        def embed_texts(self, texts: List[str]) -> List[List[float]]:
            return [[1.0, 0.0] if "changed" in t else [0.0, 1.0] for t in texts]

    client = _Emb()
    counts = [idx.index_embeddings(client, limit=2)["embedded"] for _ in range(3)]
    assert counts == [2, 2, 1]
    assert idx.stats()["embeddings"]["total"] == 5
    assert idx.index_embeddings(client, limit=2)["embedded"] == 0

    with contextlib.closing(idx._connect_rw()) as conn:
        idx._upsert_entry(
            conn,
            doc_key="d1",
            source_kind="favorite",
            session="wxid_alice",
            source_id="d1",
            title="doc 1",
            text="changed body",
            created_at=1,
            backend="test",
            metadata={},
        )
        conn.commit()

    before = idx.search_semantic("changed", client)
    assert before["available"] is True
    assert all(r["doc_key"] != "d1" for r in before["results"])

    assert idx.index_embeddings(client, limit=1)["embedded"] == 1
    after = idx.search_semantic("changed", client)
    assert [r["doc_key"] for r in after["results"]] == ["d1"]


def test_mcp_search_all_paginates_index_and_favorite_hits(tmp_path: Path) -> None:
    dec = tmp_path / "decrypted"
    (dec / "favorite").mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as db, db:
        db.execute(
            "CREATE TABLE fav_db_item(local_id INTEGER PRIMARY KEY, type INT, update_time INT, content TEXT)"
        )
        for i in range(1, 6):
            db.execute(
                "INSERT INTO fav_db_item VALUES(?, 1, ?, ?)",
                (i, 100 + i, f"<favitem type='1'><title>PagedTok {i}</title></favitem>"),
            )

    cfg = Config(
        db_dir=dec,
        wechat_base_dir=dec,
        keys_file=dec / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=dec / "images",
        runtime_dir=dec / "runtime",
        wxid="wxid_self",
    )
    reader = HistoryReader(dec)
    try:
        favorites = FavoritesReader(dec, reader=reader)
        idx = MultimodalIndex(dec)
        assert idx.index_favorites(favorites)["status"] == "ok"
        server = create_mcp_server(config=cfg, reader=reader, core_only=True)

        first = server.call_tool_sync(
            "wechat_core_search_all",
            {"query": "PagedTok", "include_index": True, "limit": 2, "offset": 0},
        )
        second = server.call_tool_sync(
            "wechat_core_search_all",
            {"query": "PagedTok", "include_index": True, "limit": 2, "offset": 2},
        )
        assert [h["local_id"] for h in first["favorite_results"]] == [5, 4]
        assert [h["local_id"] for h in second["favorite_results"]] == [3, 2]
        assert [h["source_id"] for h in first["index_results"]] == ["5", "4"]
        assert [h["source_id"] for h in second["index_results"]] == ["3", "2"]
    finally:
        reader.close()


def test_openai_embedding_response_rejects_duplicate_indices(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LocalEmbeddingClient(
        base_url="http://127.0.0.1:11434", model="audit-embed", provider="openai"
    )
    monkeypatch.setattr(
        client,
        "_post_json",
        lambda path, payload: {
            "data": [
                {"index": 0, "embedding": [1.0, 0.0]},
                {"index": 0, "embedding": [0.0, 1.0]},
            ]
        },
    )
    with pytest.raises(ValueError, match="indices"):
        client.embed_texts(["first", "second"])
