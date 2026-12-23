"""Local preview only. No Lark connection or model calls."""

import json
import sqlite3
import sys
import unicodedata
from collections import deque
from contextlib import closing
from datetime import datetime
from pathlib import Path

HOME = Path.home()


def clean(s):
    return " ".join(
        "".join(
            c for c in s if c.isspace() or not unicodedata.category(c).startswith("C")
        ).split()
    )


def messages(path, engine):
    with path.open(errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if engine == "C":
                if r.get("type") != "event_msg":
                    continue
                event = r.get("payload", {})
                if event.get("type") != "item_completed":
                    continue
                item = event["item"]
                who = {"UserMessage": "我", "AgentMessage": "Codex"}.get(
                    item.get("type")
                )
                if not who:
                    continue
                body = " ".join(b.get("text", "") for b in item["content"])
            else:
                if r.get("isMeta") or r.get("isSidechain") or r.get("toolUseResult"):
                    continue
                who = {"user": "我", "assistant": "Claude"}.get(r.get("type"))
                body = r.get("message", {}).get("content")
                if isinstance(body, list):
                    body = " ".join(
                        b.get("text", "") for b in body if b.get("type") == "text"
                    )
            if who and isinstance(body, str) and body.strip():
                yield (
                    who,
                    "\n".join(
                        "".join(
                            c
                            for c in line
                            if c == "\t" or not unicodedata.category(c).startswith("C")
                        )
                        for line in body.splitlines()
                    ).strip(),
                )


def sessions():
    db = HOME / ".codex/state_5.sqlite"
    if db.exists():
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
            for ts, cwd, title, file in con.execute(
                "SELECT updated_at,cwd,title,rollout_path FROM threads WHERE archived=0"
            ):
                p = Path(file)
                if p.is_file() and p.resolve().is_relative_to(HOME / ".codex/sessions"):
                    yield ts, "C", Path(cwd).name, clean(title or "")[:50], p
    root = HOME / ".claude/projects"
    for p in root.glob("*/*.jsonl"):
        if not p.resolve().is_relative_to(root):
            continue
        title = next((s for who, s in messages(p, "A") if who == "我"), "")
        if title:
            yield p.stat().st_mtime, "A", p.parent.name[-32:], title[:50], p


def main(args):
    if len(args) > 1 or (args and args[0].isdigit() and int(args[0]) == 0):
        sys.exit("python3 history.py [关键词或条数]")
    query = args[0].casefold() if args else ""
    rows = sorted(sessions(), reverse=True)
    if query.isdecimal():
        rows = rows[: int(query)]
    else:
        rows = [r for r in rows if query in " ".join(r[2:4]).casefold()][:15]
    for i, (ts, e, project, title, _) in enumerate(rows, 1):
        print(
            i,
            datetime.fromtimestamp(ts).strftime("%m-%d %H:%M"),
            "Codex" if e == "C" else "Claude",
            clean(project),
            title,
        )
    if not rows or not sys.stdin.isatty():
        return
    while s := input("输入序号看最近 8 条，回车退出 > "):
        if s.isdecimal() and 1 <= int(s) <= len(rows):
            _, e, _, _, p = rows[int(s) - 1]
            recent = deque(messages(p, e), maxlen=8)
            if not recent:
                print("没有可显示的文本消息")
            for who, body in recent:
                print(f"\n{who}  {body[:1200]}", "…" if len(body) > 1200 else "")


if __name__ == "__main__":
    main(sys.argv[1:])
