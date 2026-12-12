# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""An interactive owner-only picker. Never resolve duplicate display names implicitly."""

from __future__ import annotations

import os
import unicodedata

import click

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.social.directory import KINDS, Directory


def default_language() -> str:
    locale = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG", "")
    return "zh" if locale.lower().startswith("zh") else "en"


def line(value: str) -> str:
    text = "".join(" " if unicodedata.category(c)[0] == "C" or c in "\u2028\u2029" else c for c in value)
    return text if len(text) <= 72 else text[:71] + "…"


def pick(
    directory: Directory, login: Login, language: str, query: str = "", kind: str | None = None, limit: int = 10
) -> dict:
    zh = language == "zh"
    labels = dict(
        zip(
            KINDS,
            ("联系人", "群聊", "公众号", "服务号", "未知")
            if zh
            else ("People", "Groups", "Official", "Service", "Unknown"),
            strict=True,
        )
    )
    offset = 0
    while True:
        revision = directory.access.profile.policy().revision
        result = directory.search(login, query, kind, offset=offset, limit=limit)
        titles = []
        for name, total in result["sections"].items():
            status = ("不支持" if zh else "unsupported") if name in result["unsupported"] else str(total)
            titles.append(f"{labels[name]} {status}")
        click.echo("\n" + "   ".join(titles), err=True)
        click.echo(
            ("本页" if zh else "Page")
            + f" {offset // limit + 1}   /   "
            + str(result["total"])
            + (" 条" if zh else " results"),
            err=True,
        )
        for idx, person in enumerate(result["items"], start=1):
            click.echo(f"{idx:>2}  {labels[person['kind']]}   {line(person['display'])}   [{person['id']}]", err=True)
        message = (
            "输入序号选择，/关键词 搜索，g 群聊，p 联系人，a 全部，n 下一页，b 上一页，q 退出"
            if zh
            else "Select a number, /query, g groups, p people, a all, n next, b back, q quit"
        )
        answer = click.prompt(message, err=True).strip()
        if answer == "q":
            return {"state": "cancelled"}
        if answer.startswith("/"):
            offset, query = 0, answer[1:]
        elif answer in ("a", "p", "g"):
            offset, kind = 0, {"a": None, "p": "person", "g": "group"}[answer]
        elif answer == "n" and result["has_more"]:
            offset += limit
        elif answer == "b":
            offset = max(0, offset - limit)
        elif answer.isascii() and answer.isdigit() and len(answer) <= 3 and 1 <= int(answer) <= result["count"]:
            selected = result["items"][int(answer) - 1]
            current = directory.search(login, query, kind, offset=offset, limit=limit)
            if revision != directory.access.profile.policy().revision or current["items"] != result["items"]:
                raise ConnectionProblem("selection_changed")
            return {"state": "selected", "selection": selected}
        else:
            click.echo("选择无效" if zh else "Invalid selection", err=True)
