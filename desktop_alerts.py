"""Observe local desktop events without attaching to an agent or sending prompts."""

import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
POLL = 4


def sources(home):
    base = home / ".codex"
    db = base / "state_5.sqlite"
    if db.exists():
        with closing(
            sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as con:
            for sid, name in con.execute(
                "SELECT id,rollout_path FROM threads WHERE archived=0 AND originator='Codex Desktop'"
            ):
                path = Path(name)
                if ID.fullmatch(sid) and path.resolve().is_relative_to(
                    base / "sessions"
                ):
                    yield "C" + sid, path
    root = home / ".claude/projects"
    for path in root.glob("*/*.jsonl"):
        if ID.fullmatch(path.stem) and path.resolve().is_relative_to(root):
            yield "A" + path.stem, path


def waiting(home):
    for file in (home / ".claude/sessions").glob("*.json"):
        if not file.stem.isdecimal() or file.is_symlink():
            continue
        try:
            data = json.loads(file.read_bytes())
            if (
                data.get("entrypoint") == "claude-desktop"
                and data.get("status") == "waiting"
            ):
                os.kill(int(file.stem), 0)
                yield "A" + data["sessionId"], data["statusUpdatedAt"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue


def questions(data):
    """Only forward visible prompts and labels, never arbitrary tool arguments."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return ""
    lines = []
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        return ""
    for question in data["questions"]:
        if not isinstance(question, dict) or question.get("isSecret"):
            continue
        title = question.get("question") or question.get("title")
        if not isinstance(title, str):
            continue
        lines.append(title)
        for option in question.get("options") or []:
            if isinstance(option, dict):
                option = option.get("label")
            if isinstance(option, str):
                lines.append("- " + option)
    return "\n".join(lines)


class DesktopAlerts:
    def __init__(self, home):
        self.home = home
        self.offsets = {}
        self.turns = {}
        self.clients = {}
        self.started = time.time()
        self.waits = {}
        self.answers = {}
        self.prompts = {}

    def record(self, key, row):
        """Yield (session, event id, status, local submission identifiers, visible text)."""
        if datetime.fromisoformat(row["timestamp"]).timestamp() < self.started:
            return
        if key.startswith("A"):
            if (
                row.get("entrypoint") != "claude-desktop"
                or row.get("sessionId") != key[1:]
                or row.get("isSidechain")
                or row.get("isMeta")
                or row.get("isApiErrorMessage")
                or row.get("type") != "assistant"
            ):
                return
            message = row["message"]
            blocks = message.get("content", [])
            if isinstance(blocks, str):
                blocks = [{"type": "text", "text": blocks}]
            mid = message.get("id") or row["uuid"]
            old, parts = self.answers.get(key, (None, []))
            if mid != old:
                parts = []
                self.prompts.pop(key, None)
            for block in blocks:
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif (
                    block.get("type") == "tool_use"
                    and block.get("name") == "AskUserQuestion"
                ):
                    self.prompts[key] = questions(block.get("input"))
            self.answers[key] = (mid, parts)
            if message.get("stop_reason") == "end_turn":
                self.answers.pop(key, None)
                self.prompts.pop(key, None)
                yield key, mid, "已完成", (), "\n\n".join(parts)
            return
        p = row.get("payload") or {}
        if p.get("thread_id", key[1:]) != key[1:]:
            return
        kind = p.get("type")
        turn = p.get("turn_id") or self.turns.get(key)
        item = p.get("item") or {}
        if row.get("type") == "event_msg":
            if kind == "task_started":
                self.turns[key] = turn
            elif kind == "item_completed" and item.get("type") == "UserMessage":
                self.turns[key] = turn
                if item.get("client_id"):
                    self.clients.setdefault((key, turn), set()).add(item["client_id"])
            elif (
                kind == "item_completed"
                and item.get("type") == "AgentMessage"
                and item.get("phase") != "commentary"
            ):
                self.answers[key] = (
                    turn,
                    " ".join(b.get("text", "") for b in item.get("content", []))
                    or item.get("text", ""),
                )
            elif kind in ("task_complete", "turn_aborted") and turn:
                last, text = self.answers.pop(key, (None, ""))
                if kind == "task_complete" and p.get("root_turn_id", turn) == turn:
                    yield (
                        key,
                        turn,
                        "已完成",
                        self.identifiers(key, turn),
                        p.get("last_agent_message") or (text if last == turn else ""),
                    )
                self.clients.pop((key, turn), None)
                if self.turns.get(key) == turn:
                    self.turns.pop(key, None)
        elif (
            row.get("type") == "response_item"
            and kind == "function_call"
            and p.get("name") in ("request_user_input", "request_user_input_async")
        ):
            yield (
                key,
                p["call_id"],
                "需要确认",
                self.identifiers(key, turn),
                questions(p.get("arguments")),
            )

    def identifiers(self, key, turn):
        return (turn, *self.clients.get((key, turn), ()))

    def poll(self):
        events = []
        files = dict(sources(self.home))
        for key, path in files.items():
            try:
                info = path.stat()
                inode, pos = self.offsets.get(path, (None, 0))
                if inode is None and info.st_mtime < self.started:
                    self.offsets[path] = (info.st_ino, info.st_size)
                    continue
                if inode != info.st_ino or pos > info.st_size:
                    pos = 0
                if pos == info.st_size:
                    continue
                with path.open("rb") as stream:
                    stream.seek(pos)
                    while line := stream.readline():
                        if not line.endswith(b"\n"):
                            break
                        pos = stream.tell()
                        if not any(
                            word in line
                            for word in (
                                b"event_msg",
                                b"request_user_input",
                                b"claude-desktop",
                            )
                        ):
                            continue
                        try:
                            events.extend(self.record(key, json.loads(line)))
                        except (ValueError, KeyError, TypeError, AttributeError):
                            continue
                    self.offsets[path] = (info.st_ino, pos)
            except OSError:
                continue
        # Each marker is an empty file created by our optional PermissionRequest hook.
        for marker in (self.home / ".mac-pilot/permissions").glob("*.*.*"):
            sid, turn, nonce = marker.name.split(".", 2)
            if not ID.fullmatch(sid) or not ID.fullmatch(turn):
                continue
            try:
                key = "C" + sid
                if key in files and marker.stat().st_mtime >= self.started:
                    events.append(
                        (
                            key,
                            "permission-" + nonce,
                            "需要授权",
                            self.identifiers(key, turn),
                            "",
                        )
                    )
                marker.unlink()
            except OSError:
                continue
        current = dict(waiting(self.home))
        for key, stamp in current.items():
            if key in files and self.waits.get(key) != stamp:
                events.append(
                    (key, str(stamp), "需要确认", (), self.prompts.pop(key, ""))
                )
        self.waits = current
        return events


async def monitor(bot, home):
    watcher = None
    pending = {}
    while True:
        try:
            if not bot.alerts_enabled():
                watcher = None
                pending.clear()
            else:
                if watcher is None:
                    watcher = DesktopAlerts(home)
                for event in await asyncio.to_thread(watcher.poll):
                    pending.setdefault(event[:2], (event, 0))
                if pending:
                    await asyncio.sleep(1)
                for token, (event, attempts) in list(pending.items()):
                    if not bot.alerts_enabled():
                        break
                    try:
                        await bot.desktop_notice(*event)
                    except Exception as err:
                        print("desktop delivery", type(err).__name__, flush=True)
                        if attempts < 2:
                            pending[token] = (event, attempts + 1)
                            continue
                    pending.pop(token)
        except Exception as err:
            print("desktop alerts", type(err).__name__, flush=True)
        await asyncio.sleep(POLL)
