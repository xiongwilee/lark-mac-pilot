"""Local project roots in desktop sidebar order. No recursive workspace scan."""

import json
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path


def usable(path):
    return (
        path.is_absolute()
        and path != Path("/")
        and path.is_dir()
        and path.resolve() == path
    )


def codex(home):
    result = {}
    base = home / ".codex"
    try:
        with closing(
            sqlite3.connect(
                (base / ".codex-global-state.sqlite").as_uri() + "?mode=ro",
                uri=True,
                timeout=1,
            )
        ) as db:
            values = {
                k: json.loads(v)
                for k, v in db.execute(
                    "SELECT key,value FROM settings WHERE key IN ('local-projects','project-order','unified-sidebar-project-order-v1')"
                )
            }
        records = values["local-projects"]
        ids = [
            s.removeprefix("codex:project:")
            for s in values.get("unified-sidebar-project-order-v1", [])
            if s.startswith("codex:project:")
        ]
        for key in dict.fromkeys(ids + values.get("project-order", []) + list(records)):
            if key not in records:
                continue
            item = records[key]
            for root in item["rootPaths"]:
                p = Path(root)
                if usable(p):
                    result[p] = item.get("name") or p.name
        return result
    except (sqlite3.Error, OSError, ValueError, AttributeError, KeyError, TypeError):
        result.clear()
    if not (base / "state_5.sqlite").exists():
        return {}
    with closing(
        sqlite3.connect(
            (base / "state_5.sqlite").as_uri() + "?mode=ro", uri=True, timeout=1
        )
    ) as db:
        for root, name in db.execute(
            "SELECT r.path,p.name FROM projects p JOIN project_roots r ON p.id=r.project_id ORDER BY p.position,r.position"
        ):
            p = Path(root)
            if usable(p):
                result[p] = name or p.name
    return result


def github_key(path):
    try:
        config = (path / ".git/config").read_text(errors="replace")
    except OSError:
        return ""
    origin = re.search(r'(?im)^\[remote "origin"\]\s*([^\[]*)', config)
    if origin:
        match = re.search(
            r"(?im)^\s*url\s*=\s*[^\n]*?github\.com[:/]([\w.-]+/[\w.-]+)", origin[1]
        )
        if match:
            return match[1].removesuffix(".git").casefold()
    return ""


def claude(home, ordered=True):
    base = home / "Library/Application Support/Claude"
    result = {}
    order = []
    sessions = base / "claude-code-sessions"
    try:
        account = json.loads((base / "config.json").read_text())["bootSideSessions"][
            "accountUuid"
        ]
        if not re.fullmatch("[0-9a-f-]{36}", account):
            return {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    sessions = sessions / account
    activity = {}
    for file in sessions.rglob("local_*.json"):
        try:
            item = json.loads(file.read_text())
            if item.get("isArchived"):
                continue
            path = Path(item.get("originCwd") or item.get("cwd") or "")
            if not usable(path) or path.is_relative_to(base / "scratch-workspaces"):
                continue
            activity[path] = max(
                activity.get(path, 0), int(item.get("lastActivityAt") or 0)
            )
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    paths = sorted(activity, key=activity.get, reverse=True)
    if not ordered:
        return {p: p.name for p in paths}
    try:
        order = json.loads(
            subprocess.check_output(
                ["node", str(Path(__file__).with_suffix(".cjs")), account], timeout=3
            )
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        print("Claude sidebar order unavailable, using session activity", flush=True)
    repos = {p: github_key(p) for p in paths}
    for key in order:
        for p in paths:
            if key == str(p) or (key and key == repos[p]):
                repo = repos[p].split("/")[-1]
                result.setdefault(
                    p, repo if repo and repo != p.name.casefold() else p.name
                )
    for p in paths:
        result.setdefault(p, p.name)
    return result


def projectless(home):
    """Only include desktop-managed scratch roots, never arbitrary CLI working directories."""
    paths = set()
    base = home / ".codex"
    try:
        with closing(
            sqlite3.connect(
                (base / ".codex-global-state.sqlite").as_uri() + "?mode=ro",
                uri=True,
                timeout=1,
            )
        ) as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key='projectless-thread-ids'"
            ).fetchone()
            ids = set(json.loads(row[0])) if row else set()
        with closing(
            sqlite3.connect(
                (base / "state_5.sqlite").as_uri() + "?mode=ro", uri=True, timeout=1
            )
        ) as db:
            for sid, root in db.execute("SELECT id,cwd FROM threads WHERE archived=0"):
                path = Path(root)
                if (
                    sid in ids
                    and path.is_relative_to(home / "Documents/Codex")
                    and usable(path)
                ):
                    paths.add(path)
    except (sqlite3.Error, ValueError, TypeError, OSError):
        pass
    base = home / "Library/Application Support/Claude"
    try:
        account = json.loads((base / "config.json").read_text())["bootSideSessions"][
            "accountUuid"
        ]
        if re.fullmatch("[0-9a-f-]{36}", account):
            for path in (base / "scratch-workspaces" / account).glob("*/scratch-*"):
                if usable(path):
                    paths.add(path)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return paths
