import asyncio as aio
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from collections import deque
from contextlib import closing
from datetime import datetime
from pathlib import Path

import desktop_alerts
import rendering
import review
import sidebar
from decisions import Decisions
from engines import (
    CLAUDE_MODES,
    FULL,
    LOCAL_PROJECT,
    ClaudeAuthError,
    EngineError,
    check_claude_available,
    check_claude_login,
    desktop_history,
    desktop_policy,
    desktop_result,
    idle_desktop_session,
    open_claude_desktop,
    open_project,
    release_claude,
    run,
    side_answer,
)
from history import HOME, messages, sessions

BASE = HOME / ".mac-pilot"
ROOT = HOME / "Workspace"
TEST = BASE / "test"
ENG = {"C": "Codex", "A": "Claude"}
PROGRESS_INTERVAL = 5
HEARTBEAT_INTERVAL = 30
HOME_BUTTON = ("回到工作台", "工作台")
LOGIN_BUTTON = ("重新检查登录", "检查 Claude 登录")
NEW_CHAT_BUTTON = ("新建会话（项目无关）", "新建会话")
os.umask(0o077)


SHORTCUTS = {
    "/": "工作台",
    "/home": "工作台",
    "/help": "快捷指令",
    "/?": "快捷指令",
    "/last": "最近结果",
    "/recent": "最近会话",
    "/projects": "项目",
    "/new": "新建会话",
    "/takeover": "接管当前会话",
    "/codex": "切换到 Codex",
    "/claude": "切换到 Claude",
    "/windows": "选择窗口截图",
    "/screen": "全屏截图",
    "/sync": "Claude 桌面同步",
    "/sync on": "开启 Claude 桌面同步",
    "/sync off": "关闭 Claude 桌面同步",
    "/notify": "桌面通知",
    "/notify on": "开启桌面通知",
    "/notify off": "关闭桌面通知",
    "/pending": "等待我回答",
    "/status": "状态",
    "/stop": "停止",
    "/exit": "退出",
}
SHORTCUT_HELP = """**导航**
`/` 工作台　`/last` 最近完成的结果
`/recent` 最近会话　`/projects` 项目列表
`/search 关键词` 搜索会话　`/new` 新建无项目会话

**只追问，不接管**
`/btw 问题` 或 `/side 问题`，引用追问结果可继续问。

**切换 Agent**
`/takeover` 接管当前会话
`/codex` 切换到 Codex　`/claude` 切换到 Claude

**任务和截图**
`/sync` Claude 完成后自动在桌面打开原会话
`/notify` 桌面任务通知开关
`/pending` 等待选择　`/status` 任务状态
`/windows` 选择窗口　`/screen` 截取主屏幕
`/stop` 停止当前任务或等待　`/exit` 退出会话

发送 `/help` 重新查看。"""


SIDE = re.compile(r"^(?:[/／](?:btw|side)|追问)(?:\s+|$)", re.I)


def side_button(key):
    return ("只追问", "旁问 " + key)


def side_history(file, engine):
    # Limit both per-message size and the total sent to the matching agent.
    recent = deque(
        ((who, safe(body)[-4000:]) for who, body in messages(file, engine)), maxlen=24
    )
    context = []
    left = 24000
    for who, body in reversed(recent):
        context.append((who, body[-left:]))
        left -= len(body)
        if left <= 0:
            break
    return context[::-1]


def shortcut(text):
    if not text.startswith(("/", "／")):
        return text
    cmd = "/" + text[1:].casefold()
    if cmd.split(maxsplit=1)[0] == "/search":
        parts = text.split(maxsplit=1)
        return "搜索 " + parts[1] if len(parts) == 2 else "快捷指令"
    return SHORTCUTS.get(cmd, text)


def safe(text):
    text = re.sub(
        r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[已隐藏]",
        text,
    )
    return re.sub(
        r'(?i)(?:sk-|ghp_|gho_|github_pat_|xox[bap]-)[\w-]{8,}|(?:password|secret|token|api[_-]?key|authorization|密码|密钥)["\s:=]+[^\n]+',
        "[已隐藏]",
        text,
    )


def standalone(path):
    return (
        path == TEST
        or path.parent == BASE / "chats"
        or path.is_relative_to(
            HOME / "Library/Application Support/Claude/scratch-workspaces"
        )
        or (
            path.is_relative_to(HOME / "Documents/Codex")
            and path in sidebar.projectless(HOME)
        )
    )


def context_name(path):
    return "无项目" if standalone(path) else path.name


def desktop_buttons(key):
    if re.fullmatch(r"A[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", key):
        return [("在 Claude 桌面端继续", "交接桌面 " + key)]
    return []


def new_button(agent, path):
    if standalone(path):
        return (NEW_CHAT_BUTTON[0], f"新建 {ENG[agent]} --standalone")
    return ("在项目中新建会话", f"新建 {ENG[agent]} {path}")


def new_directory():
    root = BASE / "chats"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root:
        raise ValueError("Invalid chat directory")
    return Path(tempfile.mkdtemp(prefix="chat-", dir=root))


def project_root(engine):
    return HOME / "Workspace" / "MacPilot" / ENG[engine]


def valid_project_name(name):
    return bool(
        re.fullmatch(r"[\w][\w .-]{0,63}", name) and not name.endswith((" ", "."))
    )


def create_project(engine, name):
    if not valid_project_name(name):
        raise ValueError("Invalid project name")
    root = project_root(engine)
    # Never traverse a symlink or adopt an existing directory on name collision.
    fd = os.open(HOME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in root.relative_to(HOME).parts:
            try:
                os.mkdir(component, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        os.mkdir(name, mode=0o700, dir_fd=fd)
    finally:
        os.close(fd)
    return root / name


def projects(engine="", ordered=False):
    result = {}
    if engine != "A":
        result.update(sidebar.codex(HOME))
    if engine != "C":
        for path, name in sidebar.claude(HOME, ordered).items():
            if path.parent != BASE / "chats":
                result.setdefault(path, name)
    # Keep desktop ordering once a new workspace appears in the native sidebar.
    local = {}
    for code in [engine] if engine else ENG:
        root = project_root(code)
        try:
            if sidebar.usable(root):
                for path in sorted(root.iterdir()):
                    if (
                        path not in result
                        and valid_project_name(path.name)
                        and sidebar.usable(path)
                    ):
                        local[path] = path.name
        except (OSError, RuntimeError):
            continue
    result = local | result
    if not engine:
        result[TEST] = "test"
        for path in sidebar.projectless(HOME):
            result.setdefault(path, "无项目")
        for path in (BASE / "chats").glob("chat-*"):
            if sidebar.usable(path):
                result[path] = "无项目"
    return result


def resolve_project(name, engine):
    if name == "test":
        return TEST
    # Button routes carry an exact path. Never accept a path outside the live roots.
    if name.startswith("/"):
        path = Path(name)
        return path if path in projects() else None
    matches = [
        p
        for p, label in projects(engine, ordered=True).items()
        if name in (p.name, label)
    ]
    return matches[0] if len(matches) == 1 else None


def project_index(engine, rows):
    paths = projects(engine, ordered=True)
    counts = dict.fromkeys(paths, 0)
    for key, (_, path, _, _) in rows.items():
        if path in counts and (not engine or key.startswith(engine)):
            counts[path] += 1
    return list(paths.items()), counts


def catalog():
    rows = {}
    allowed = set(projects())
    dirs = {}
    dbpath = HOME / ".codex/state_5.sqlite"
    if dbpath.exists():
        with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as db:
            dirs = dict(
                db.execute("select rollout_path,cwd from threads where archived=0")
            )
    for ts, e, _, title, p in sessions():
        if e == "C":
            cwd = dirs.get(str(p))
            sid = p.stem[-36:]
        else:
            sid = p.stem
            cwd = None
            with p.open(errors="replace") as f:
                for i, line in enumerate(f):
                    if i > 100:
                        break
                    try:
                        cwd = json.loads(line).get("cwd")
                    except ValueError:
                        continue
                    if cwd:
                        break
        if not cwd or not re.fullmatch("[0-9a-f-]{36}", sid):
            continue
        directory = Path(cwd).resolve()
        if directory not in allowed:
            continue
        rows[e + sid] = (ts, directory, title, p)
    return dict(sorted(rows.items(), key=lambda r: r[1][0], reverse=True))


def card(title, body, buttons):
    elements = [{"tag": "div", "text": {"tag": "plain_text", "content": body}}]
    for i in range(0, len(buttons), 3):
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": label},
                        "value": {"pilot": nonce},
                        "type": "default",
                        **({"disabled": True} if not nonce else {}),
                    }
                    for label, nonce in buttons[i : i + 3]
                ],
            }
        )
    return {
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "blue",
        },
        "elements": elements,
    }


async def cli(*args, body=None):
    p = await aio.create_subprocess_exec(
        "lark-cli",
        *args,
        stdin=aio.subprocess.PIPE,
        stdout=aio.subprocess.PIPE,
        stderr=aio.subprocess.DEVNULL,
    )
    try:
        out, _ = await aio.wait_for(p.communicate(body), 35)
    except TimeoutError:
        p.kill()
        await p.wait()
        raise
    if p.returncode:
        raise RuntimeError("Lark CLI")
    return json.loads(out)


class Pilot:
    def __init__(self):
        self.owner = (BASE / "owner").read_text().strip()
        self.chat = (BASE / "chat").read_text().strip()
        if not self.owner or not self.chat:
            raise RuntimeError("Missing owner or private chat ID")
        self.db = sqlite3.connect(BASE / "routes.db", isolation_level=None)
        self.db.execute(
            "create table if not exists routes(id text primary key, value text, expiry real)"
        )
        self.db.execute(
            "create table if not exists preferences(owner text primary key, agent text)"
        )
        # Upgrade even an expired focus, without restoring its conversation.
        self.db.execute(
            "insert or ignore into preferences(owner,agent) "
            "select ?,substr(value,1,1) from routes where id='focus' "
            "and substr(value,1,1) in ('A','C')",
            (self.owner,),
        )
        self.jobs = {}
        self.transfers = {}
        self.side_tasks = {}
        self.side_cards = {}
        self.decisions = Decisions(self)
        self.pending = {}
        self.results = {}
        self.lock = aio.Lock()

    def get(self, key):
        row = self.db.execute(
            "select value from routes where id=? and expiry>?", (key, time.time())
        ).fetchone()
        return row[0] if row else ""

    def put(self, key, value, ttl=1800):
        self.db.execute(
            "insert or replace into routes values(?,?,?)",
            (key, value, time.time() + ttl),
        )

    async def send(
        self,
        title,
        body,
        buttons=(),
        target="",
        update="",
        rich=False,
        groups=(),
        footer="",
        edit_only=False,
    ):
        if edit_only and not update:
            return None
        body = safe(body)[:3500] or "暂无内容"
        codes = [
            (label, "home" if cmd == "工作台" else secrets.token_hex(12) if cmd else "")
            for label, cmd in buttons
        ]

        def build():
            if rich or buttons:
                return rendering.rich_card(
                    title, body, codes, markdown=rich, groups=groups, footer=footer
                )
            return card(title, body, codes)

        if update:
            try:
                await cli(
                    "im",
                    "messages",
                    "patch",
                    "--as",
                    "bot",
                    "--message-id",
                    update,
                    "--data",
                    "-",
                    body=json.dumps(
                        {"content": json.dumps(build(), ensure_ascii=False)}
                    ).encode(),
                )
                self.db.execute(
                    "delete from routes where substr(id,1,?)=?",
                    (len(update) + 1, update + ":"),
                )
                for (_, code), (_, cmd) in zip(codes, buttons):
                    if code and code != "home":
                        self.put(
                            update + ":" + code,
                            cmd,
                            86400 if cmd.startswith(("通知进入 ", "旁问 ")) else 1800,
                        )
                if target:
                    self.put(update, target, 86400)
                if title == "Mac Pilot 3 · Mac mini 在线":
                    self.put("board", update)
                return update
            except (RuntimeError, ValueError, OSError, TimeoutError):
                print("card patch failed", flush=True)
                if edit_only:
                    return None
        variants = [build()] if buttons or rich else []
        if buttons:
            variants.append(card(title, body, codes))
        variants.append({"text": title + "\n" + body})
        # A transport timeout can occur after Lark has accepted a message.
        delivery_id = secrets.token_hex(12)
        for payload in variants:
            interactive = "text" not in payload
            try:
                result = await cli(
                    "im",
                    "+messages-send",
                    "--as",
                    "bot",
                    "--chat-id",
                    self.chat,
                    "--msg-type",
                    "interactive" if interactive else "text",
                    "--content",
                    "-",
                    "--idempotency-key",
                    delivery_id,
                    body=json.dumps(payload, ensure_ascii=False).encode(),
                )
                mid = result["data"]["message_id"]
                if interactive and title == "Mac Pilot 3 · Mac mini 在线":
                    self.put("board", mid)
                    self.put("board:" + mid, "1")
                if target:
                    self.put(mid, target, 86400)
                for (_, code), (_, cmd) in zip(codes, buttons):
                    if code and code != "home":
                        self.put(
                            mid + ":" + code,
                            cmd,
                            86400 if cmd.startswith(("通知进入 ", "旁问 ")) else 1800,
                        )
                print("sent", title.split(" · ")[0], interactive, flush=True)
                return mid
            except Exception:
                print("delivery error", interactive, flush=True)
                if not interactive:
                    raise

    async def event(self, d):
        iscard = d.get("type") == "card.action.trigger"
        if (
            d.get("chat_id") != self.chat
            or d.get("operator_id" if iscard else "sender_id") != self.owner
        ):
            return
        stamp = int(d.get("timestamp", 0))
        if abs(time.time() - stamp / (1000000 if stamp > 10**15 else 1000)) > 300:
            return
        if iscard:
            val = d["action_value"]
            token = (json.loads(val) if isinstance(val, str) else val).get("pilot", "")
            # Home is navigation only, after owner/chat/freshness checks. No expiring route.
            cmd = (
                "工作台" if token == "home" else self.get(d["message_id"] + ":" + token)
            )
            if not cmd:
                return
            uid = d["event_id"]
        else:
            if (
                d.get("type"),
                d.get("chat_type"),
                d.get("sender_type"),
                d.get("message_type"),
            ) != ("im.message.receive_v1", "p2p", "user", "text"):
                return
            cmd = d["content"].strip()
            uid = d["message_id"]
        if not uid or not cmd or self.get("seen:" + uid):
            return
        self.put("seen:" + uid, "1", 86400)
        self.db.execute("delete from routes where expiry<?", (time.time(),))
        print("received", "card" if iscard else "text", flush=True)
        origin = d["message_id"] if iscard else ""
        reply = d.get("reply_to", "")
        if not origin and reply and (engine := self.get("project-input:" + reply)):
            return await self.finish_project(engine, reply, cmd)
        if not origin and not reply:
            cmd = shortcut(cmd)
        if not origin and (SIDE.match(cmd) or (reply and reply in self.side_cards)):
            return await self.dispatch(cmd, reply)
        if await self.decisions.route(cmd, reply, origin):
            return
        await self.dispatch(cmd, reply, origin)

        if cmd.startswith(
            ("新建 ", "继续 ", "进入会话 ", "通知进入 ", "释放接管 ", "本地接管 ")
        ) or cmd in (
            "退出",
            "新建会话",
        ):
            if board := self.get("board"):
                await self.dispatch("状态", origin=board)

    def select(self, key, p, *, policy=None):
        if policy is None:
            policy = self.access(key, p)
        self.put("takeover", policy)
        self.put("writable", key if policy else "")
        self.db.execute(
            "insert or replace into preferences(owner,agent) values(?,?)",
            (self.owner, key[0]),
        )
        self.put("focus", key)
        self.put("label:" + key, ENG[key[0]] + " · " + context_name(p), 86400)
        self.put("dir:" + key, str(p), 86400)
        self.put("last:" + str(p) + ":" + key[0], key, 86400)

    def access(self, key, path):
        if (
            key
            and self.get("focus") == key
            and self.get("writable") == key
            and self.get("dir:" + key) == str(path)
        ):
            return self.get("takeover")
        return ""

    def takeover_button(self, key, *, current=False):
        if (
            self.get("focus") == key
            and self.get("writable") == key
            and self.get("takeover")
        ):
            mode = self.get("takeover")
            return (
                "当前 · " + mode
                if mode in CLAUDE_MODES or mode == FULL
                else "已接管 · 可写",
                "",
            )
        label = "接管当前会话（可写）" if current else "接管此会话（可写）"
        return (label, "通知进入 " + key)

    def clear_claude_access(self, key):
        if key and self.get("focus") == key and self.get("writable") == key:
            self.put("writable", "")
            self.put("takeover", "")

    async def login_blocked(self, key, error):
        self.clear_claude_access(key)
        await self.send(
            "Claude · 登录检查未通过",
            str(error)
            + "\n未释放桌面进程，未提交消息。登录后请重新发送，系统不会自动重发。",
            [LOGIN_BUTTON, HOME_BUTTON],
        )

    async def claude_ready(self, key):
        try:
            await aio.to_thread(check_claude_login)
        except ClaudeAuthError as exc:
            await self.login_blocked(key, exc)
            return False
        return True

    async def release_for_reply(self, key, path, file, policy):
        """Release only the selected session. The caller submits the original text once."""
        sid = key[1:]
        if not file or file.stem != sid or not file.is_file():
            raise EngineError("原会话记录已失效，未释放。")
        if any(job["cwd"] == path for job in self.jobs.values()):
            raise EngineError("项目中还有任务执行，未释放。")
        worker = await aio.to_thread(
            idle_desktop_session, sid, path, wait_for_stable=True
        )
        if worker:
            live = await aio.to_thread(desktop_policy, "A", sid, path)
            if (
                policy not in CLAUDE_MODES
                or live != policy
                or self.get("focus") != key
                or self.get("dir:" + key) != str(path)
                or not file.is_file()
            ):
                raise EngineError("当前会话、目录或权限已变化，未释放。")
            await release_claude(sid, path, worker)
        check_claude_available(sid)

    async def offer_release(self, key, path, title, task=None):
        label = "Claude · " + context_name(path)
        try:
            worker = await aio.to_thread(idle_desktop_session, key[1:], path)
        except EngineError as err:
            return await self.send(
                label + " · 未接管",
                str(err) + " 当前对话保持不变，消息未提交。",
                [side_button(key), ("重新检查", "通知进入 " + key), HOME_BUTTON],
            )
        if not worker:
            return await self.send(
                label + " · 未接管",
                "桌面占用已变化，请重新进入。",
                [("重新检查", "通知进入 " + key)],
            )
        now = time.monotonic()
        self.transfers = {k: v for k, v in self.transfers.items() if v[0] > now}
        token = secrets.token_hex(12)
        self.transfers[token] = (now + 180, key, path, worker, task)
        body = (
            safe(title)[:100]
            + "\n「只追问」保留桌面进程，仅根据近期对话回答。释放会停止该空闲进程并接管，桌面可能断开。接管后沿用 Claude 桌面权限，完全访问可操作项目外文件和网络。按钮 3 分钟内有效。"
        )
        if task is not None:
            body += "\n\n刚才的消息：\n" + safe(task)[:300]
        return await self.send(
            label + " · 桌面占用中",
            body,
            [
                side_button(key)
                if task is None
                else ("只追问，不释放", "旁问原文 " + token),
                ("释放并接管" if task is None else "释放并发送", "释放接管 " + token),
                HOME_BUTTON,
            ],
        )

    def sync_enabled(self):
        return self.get("claude-sync:" + self.owner) != "off"

    async def sync_claude(self, dest, path):
        # Only hand off the exact transcript after the CLI has exited. Never replay a prompt.
        row = (await aio.to_thread(catalog)).get(dest)
        if (
            not row
            or row[1] != path
            or not row[3]
            or row[3].stem != dest[1:]
            or not row[3].is_file()
        ):
            raise EngineError("原会话记录尚不可用。")
        await open_claude_desktop(dest[1:], path)

    def alerts_enabled(self):
        return self.get("alerts:" + self.owner) == "on"

    def set_alerts(self, enabled):
        self.put("alerts:" + self.owner, "on" if enabled else "off", float("inf"))

    async def desktop_notice(self, key, event, status, identifiers, content=""):
        marker = f"notice:{key}:{event}"
        if (
            not self.alerts_enabled()
            or self.get(marker)
            or any(value and self.get("relay:" + value) for value in identifiers)
        ):
            return
        row = (await aio.to_thread(catalog)).get(key)
        if not row or not self.alerts_enabled():
            return
        _, path, title, _ = row
        label = ENG[key[0]] + " · " + safe(context_name(path))
        heading = (
            rendering.inline(label)[:140]
            + "\n"
            + rendering.inline(safe(" ".join(title.split())))[:100]
        )
        body = safe(content) if isinstance(content, str) else ""
        if status == "已完成" and not body.strip():
            body = "本轮未记录可显示的回复。"
        if status in ("需要确认", "需要授权"):
            body += "\n\n请在桌面处理提问或授权。接管不会自动批准。"
        # Page the reply independently so a long first paragraph cannot push all text off page one.
        parts = [heading + "\n\n---\n\n" + part for part in rendering.pages(body, 3000)]
        await self.show_result("", "桌面任务 · " + status, parts, key, notice=True)
        self.put(marker, "1", 86400)

    def remember_side(self, mid, key, history):
        if mid:
            self.side_cards[mid] = (key, history)
            value = self.side_cards[mid]

            def expire():
                if self.side_cards.get(mid) is value:
                    self.side_cards.pop(mid)

            aio.get_running_loop().call_later(1800, expire)

    async def ask_side(self, key, question, history=()):
        if key:
            key = self.get("alias:" + key) or key
        row = (await aio.to_thread(catalog)).get(key)
        if not row or not row[3] or not row[3].is_file():
            return await self.send(
                "无法追问",
                "请先选择有历史消息的会话，或引用有效的任务卡片。",
                [HOME_BUTTON],
            )
        title = ENG[key[0]] + " · 只追问 · " + safe(context_name(row[1]))[:48]
        if not question:
            mid = await self.send(
                title,
                safe(row[2])[:100]
                + "\n请在 30 分钟内引用回复这张卡片。仅参考近期对话，不接管、不写入原会话。",
                [HOME_BUTTON],
            )
            self.remember_side(mid, key, history)
            return
        if key in self.side_tasks:
            return await self.send(title, "这条会话的追问仍在回答中，请稍后再问。")
        if len(question) > 4000:
            return await self.send(title, "追问最多 4000 字，请精简后重试。")
        await self.send(
            title, "已收到追问。只参考近期对话，不影响主任务。", [HOME_BUTTON]
        )
        self.side_tasks[key] = aio.create_task(
            self.answer_side(key, row[3], title, question, history)
        )

    async def answer_side(self, key, file, title, question, history):
        try:
            try:
                context = await aio.to_thread(side_history, file, key[0])
                if not context:
                    raise EngineError("暂时没有可读取的对话，请稍后重试。")
                answer = safe(await side_answer(key[0], [*context, *history], question))
            except (
                EngineError,
                TimeoutError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as exc:
                detail = (
                    str(exc)
                    if isinstance(exc, EngineError)
                    else "追问超时或无法读取对话，请稍后重试。"
                )
                buttons = (
                    [LOGIN_BUTTON, HOME_BUTTON]
                    if isinstance(exc, ClaudeAuthError)
                    else [HOME_BUTTON]
                )
                await self.send(title, detail + " 原会话未变更。", buttons)
                return
            follow = [
                *history,
                ("我", safe(question)[:1200]),
                (ENG[key[0]], answer[:1800]),
            ][-8:]
            await self.show_result(
                "", title, rendering.pages(answer, 2900), key, side=follow
            )
        except Exception as exc:
            print("side delivery error", type(exc).__name__, flush=True)
        finally:
            self.side_tasks.pop(key, None)

    async def finish_project(self, engine, reply, name):
        retry = [("重新输入", "创建项目 " + engine), HOME_BUTTON]
        if engine not in ENG:
            return await self.send(
                "创建入口已失效", "请从项目列表重新创建。", [HOME_BUTTON]
            )
        if not valid_project_name(name):
            return await self.send(
                "项目名不可用",
                "请用 1–64 个字，支持中文、字母、数字、下划线和内部空格、点、短横线。请勿输入路径。",
                retry,
            )
        try:
            path = await aio.to_thread(create_project, engine, name)
        except FileExistsError:
            return await self.send("项目已存在", "未覆盖原目录，请换一个名字。", retry)
        except OSError:
            return await self.send("创建失败", "请检查项目目录和 Mac 写入权限。", retry)
        self.put("project-input:" + reply, "used", 86400)
        return await self.send(
            f"{ENG[engine]} · 项目已创建",
            f"{path}\n当前会话保持不变。可新建会话，或在桌面端打开项目。",
            [
                new_button(engine, path),
                ("在桌面端打开项目", f"桌面项目 {engine} {name}"),
                ("查看项目列表", f"浏览 {engine} 项目"),
                HOME_BUTTON,
            ],
        )

    async def dispatch(self, cmd, reply="", origin=""):
        send = self.send
        current = self.get("focus")
        preferred = self.db.execute(
            "select agent from preferences where owner=?", (self.owner,)
        ).fetchone()
        agent = current[:1] or (
            preferred[0] if preferred and preferred[0] in ENG else ""
        )
        target = self.get(reply) if reply else current
        if not origin:
            match = SIDE.match(cmd)
            if match or (reply and reply in self.side_cards):
                key, history = self.side_cards.get(
                    reply,
                    (target or (self.get("notice-side:" + reply) if reply else ""), ()),
                )
                return await self.ask_side(
                    key, cmd[match.end() :].strip() if match else cmd, history
                )
        if origin and cmd.startswith("旁问 "):
            return await self.ask_side(cmd.split()[1], "")
        if origin and cmd.startswith("旁问原文 "):
            request = self.transfers.pop(cmd.split()[-1], None)
            if not request or request[0] < time.monotonic() or not request[4]:
                return await send("追问已失效", "请重新发送 /btw 问题。", [HOME_BUTTON])
            return await self.ask_side(request[1], request[4])
        if cmd == "检查 Claude 登录":
            if await self.claude_ready(""):
                return await send(
                    "Claude · 已登录",
                    "CLI 已报告登录成功。可重新接管或发送任务。",
                    [HOME_BUTTON],
                )
            return
        if cmd in ("接管当前会话", "接管"):
            if not current or current[1:].startswith("new"):
                return await send(
                    "接管当前会话",
                    "请先选择已有会话，或在新会话发送第一条消息。",
                    [HOME_BUTTON],
                )
            return await send(
                "接管当前会话",
                self.get("label:" + current)
                + "\n接管后跟随原会话权限。完全访问可操作项目外文件、网络和插件。",
                [self.takeover_button(current, current=True), HOME_BUTTON],
            )
        if cmd in ("Claude 桌面同步", "开启 Claude 桌面同步", "关闭 Claude 桌面同步"):
            if cmd != "Claude 桌面同步":
                self.put(
                    "claude-sync:" + self.owner,
                    "on" if cmd.startswith("开启") else "off",
                    float("inf"),
                )
            enabled = self.sync_enabled()
            return await send(
                "Claude 桌面同步 · " + ("已开启" if enabled else "已关闭"),
                "开启后，每轮 Claude 正常完成时会在 Mac 上打开原会话，屏幕前的人可能看到内容。继续发消息时会自动释放当前会话的空闲桌面进程。只追问不释放，也不触发同步。",
                [
                    ("关闭自动同步", "关闭 Claude 桌面同步")
                    if enabled
                    else ("开启自动同步", "开启 Claude 桌面同步"),
                    HOME_BUTTON,
                ],
            )
        if cmd in ("桌面通知", "开启桌面通知", "关闭桌面通知"):
            if cmd != "桌面通知":
                self.set_alerts(cmd == "开启桌面通知")
            enabled = self.alerts_enabled()
            return await send(
                "桌面通知 · " + ("已开启" if enabled else "已关闭"),
                "接收桌面任务的完整回复和待确认问题。仅点击接管才切换会话，接管后持续可写。",
                [
                    ("关闭桌面通知", "关闭桌面通知")
                    if enabled
                    else ("开启桌面通知", "开启桌面通知"),
                    HOME_BUTTON,
                ],
            )
        if cmd == "快捷指令":
            return await send(
                "Mac Pilot · 快捷指令",
                SHORTCUT_HELP,
                [
                    NEW_CHAT_BUTTON,
                    HOME_BUTTON,
                    ("最近结果", "最近结果"),
                    ("最近会话", "最近"),
                ],
                rich=True,
            )
        if cmd == "最近结果":
            cached = self.get("latest:" + self.chat)
            if not cached:
                return await send(
                    "最近结果",
                    "过去 24 小时没有缓存的任务结果。",
                    [("最近会话", "最近"), HOME_BUTTON],
                )
            title, parts, dest = json.loads(cached)
            return await self.show_result("", title, parts, dest)
        if origin and cmd.startswith("结果页 "):
            result = self.results.get(origin)
            if result and result[0] > time.monotonic():
                _, title, parts, dest, notice, side = result
                await self.show_result(
                    origin,
                    title,
                    parts,
                    dest,
                    int(cmd.split()[1]),
                    notice=notice,
                    side=side,
                )
            else:
                await send(
                    "结果页已过期",
                    "请从会话历史查看完整回复。",
                    [HOME_BUTTON],
                    update=origin,
                    rich=True,
                    edit_only=True,
                )
            return
        if cmd == "查看项目列表":
            cmd = "项目"
        if cmd == "选择窗口截图":
            cmd = "选择画面"
        if cmd == "新建会话":
            if not agent:
                return await send(
                    "新建会话",
                    "选择 Agent，使用独立目录。",
                    [(name, f"新建 {name} --standalone") for name in ENG.values()],
                )
            cmd = f"新建 {ENG[agent]} --standalone"
        # Old "截图" callbacks opened a picker. Do not expand what they capture.
        if cmd == "截图":
            cmd = "选择画面" if origin else "全屏截图"
        if cmd in (
            "全屏截图",
            "截全屏",
            "选择画面",
            "窗口",
            "窗口截图",
            "模拟器截图",
        ) or cmd.startswith(("截图 ", "截图页 ", "截取 ")):
            return await review.review(self, cmd, target, safe)
        if cmd == "格式测试":
            return await send(
                "Mac Pilot · 格式测试",
                rendering.pages(rendering.SAMPLE)[0],
                [("选择窗口截图", "选择画面"), ("工作台", "工作台")],
                rich=True,
            )
        if cmd in ("双 Agent 测试", "双引擎测试"):
            if any(j["cwd"] == TEST for j in self.jobs.values()):
                return await send("测试正在进行", "请发送「等待我回答」查看问题。")
            await send(
                "Mac Pilot 3 · 交互测试",
                "两个 Agent 将在测试目录各问一个问题。请选择后等待各自回执。只读测试，不切换当前会话。",
            )
            for e, question in [
                (
                    "C",
                    "使用 request_user_input 工具让我单选一个界面主题，选项为浅色、深色。收到选择后仅回复「主题：」加选中值。",
                ),
                (
                    "A",
                    "使用 AskUserQuestion 工具，multiSelect 为 true，让我多选要检查的界面项：字号、间距、对比度。收到回答后仅回复「检查项：」和所有选中值。",
                ),
            ]:
                key = e + "new" + secrets.token_hex(8)
                self.put("dir:" + key, str(TEST), 86400)
                self.start_job(
                    key,
                    e,
                    "",
                    TEST,
                    "只做问答测试，不使用文件或命令工具。" + question,
                    False,
                    ENG[e] + " · 测试",
                    secrets.token_hex(5),
                )
            return
        switch = {
            "切换到 Codex": "C",
            "切换到 Claude": "A",
            "切换到Claude": "A",
            # Legacy cards still send the former label.
            "切换到 Claude Code": "A",
            "切换到Codex": "C",
            "切换到Claude Code": "A",
        }
        if cmd in switch:
            e = switch[cmd]
            directory = self.get("dir:" + current)
            if current and not directory:
                row = (await aio.to_thread(catalog)).get(current)
                if not row:
                    return await send("项目不可用", "请重新选择项目。")
                directory = str(row[1])
            p = Path(directory) if directory else new_directory()
            if p not in await aio.to_thread(projects):
                return await send("项目不可用", "请重新选择项目。")
            if current:
                self.select(current, p)
            key = self.get("last:" + str(p) + ":" + e)
            key = self.get("alias:" + key) or key
            if not key or (
                not key[1:].startswith("new")
                and key not in await aio.to_thread(catalog)
            ):
                key = e + "new" + secrets.token_hex(8)
            self.select(key, p)
            current = key
            agent = e
            cmd = "状态"
        if cmd in (
            "工作台",
            "回到工作台",
            "返回工作台",
            "/",
            "打开工作台",
            "打开工作台。",
            "打开 Mac Pilot 工作台",
            "帮助",
            "菜单",
            "状态",
            "Mac Pilot",
            "/start",
            "测试",
        ):
            disk = shutil.disk_usage(HOME).free // 2**30
            info = [
                f"运行 {len(self.jobs)} 项 · 可用空间 {disk} GB · 负载 {os.getloadavg()[0]:.1f}"
            ]
            for key, j in self.jobs.items():
                info.append(
                    f"{j['label']} · {j['stage']} · {int(time.time() - j['start'])} 秒"
                )
            if current:
                info.insert(0, "当前 · " + self.get("label:" + current))
            elif agent:
                info.insert(0, f"上次使用 · {ENG[agent]} · 请选择或新建会话。")
            try:
                records = await aio.to_thread(catalog)
            except (OSError, sqlite3.Error, ValueError):
                records = {}
                info.append("会话暂时无法读取，请刷新。")
            sections = []
            if current in records:
                sections.append(
                    (
                        "当前会话",
                        [
                            [
                                self.takeover_button(current, current=True),
                                side_button(current),
                            ]
                        ],
                    )
                )
            for code, name in ENG.items():
                recent = []
                for key, (ts, path, title, _) in records.items():
                    if key[0] != code:
                        continue
                    title = safe(" ".join(title.split())) or "未命名会话"
                    short = title[:32] + "…" if len(title) > 32 else title
                    stamp = datetime.fromtimestamp(ts).strftime("%m/%d %H:%M")
                    detail = f"{safe(context_name(path))} · {stamp}"
                    if key == current:
                        detail = "当前会话 · " + detail
                        info.insert(1, "会话 · " + short)
                    if len(recent) < 3:
                        recent.append([(f"{short}\n{detail}", f"进入会话 {key}")])
                recent.append(
                    [
                        (NEW_CHAT_BUTTON[0], f"新建 {name} --standalone"),
                        ("查看项目列表", f"浏览 {code} 项目"),
                        ("刷新", "状态"),
                    ]
                )
                sections.append((name, recent))
            sections += [
                ("截图", [[("全屏截图", "全屏截图"), ("选择窗口截图", "选择画面")]]),
                (
                    "任务与测试",
                    [
                        [
                            ("等待我回答", "等待我回答"),
                            ("双 Agent 测试", "双 Agent 测试"),
                        ]
                    ],
                ),
            ]
            return await send(
                "Mac Pilot 3 · Mac mini 在线",
                "\n".join(info),
                [button for _, rows in sections for row in rows for button in row],
                groups=[
                    (heading, [len(row) for row in rows]) for heading, rows in sections
                ],
                footer="当前权限 · "
                + self.get("takeover")
                + "\n/help 快捷指令 · /last 最近结果"
                if current and self.get("writable") == current and self.get("takeover")
                else "当前会话优先沿用桌面权限，未确认时只读。\n/help 快捷指令 · /last 最近结果",
                update=origin
                if cmd == "状态"
                and (
                    origin == self.get("board")
                    or origin
                    and self.get("board:" + origin)
                )
                else "",
            )
        if cmd == "退出":
            self.put("focus", "")
            self.put("writable", "")
            self.put("takeover", "")
            self.transfers.clear()
            self.pending.clear()
            return await send("Mac Pilot", "已退出，运行中的任务会继续。")
        if cmd == "新建项目" or cmd in ("创建项目 A", "创建项目 C"):
            code = agent if cmd == "新建项目" else cmd[-1]
            if not code:
                return await send(
                    "新建项目",
                    "请选择 Agent。",
                    [(name, "创建项目 " + key) for key, name in ENG.items()],
                )
            mid = await send(
                f"{ENG[code]} · 新建项目",
                f"请在 10 分钟内引用回复这张卡片，输入项目名，例如「旅行助手」。只填名称，不填路径。\n创建位置：{project_root(code)}",
                [("返回项目列表", f"浏览 {code} 项目"), HOME_BUTTON],
            )
            if mid:
                self.put("project-input:" + mid, code, 600)
            return
        if origin and cmd.startswith("桌面项目 "):
            _, code, name = cmd.split(" ", 2)
            if code not in ENG or not valid_project_name(name):
                return await send("项目不可用", "请重新选择。")
            path = project_root(code) / name
            if not sidebar.usable(path):
                return await send("项目不可用", "目录已移动或不可访问。")
            try:
                await open_project(code, path)
                body = "已请求桌面端打开项目。如果桌面提示信任目录，请在 Mac 上核对。"
            except (EngineError, OSError, TimeoutError):
                body = "未确认桌面端打开成功，仍可在 Lark 中新建会话。"
            return await send(
                f"{ENG[code]} · {name}", body, [new_button(code, path), HOME_BUTTON]
            )
        # Keep the originating section through pagination without changing focus.
        prefix = ""
        if cmd.startswith(("浏览 A 项目", "浏览 C 项目")):
            _, agent, cmd = cmd.split(" ", 2)
            prefix = f"浏览 {agent} "
        if cmd == "按项目查看" or cmd == "项目" or cmd.startswith("项目 "):
            engine = agent
            paths, counts = await aio.to_thread(
                lambda: project_index(engine, catalog())
            )
            size = 10
            total = max(1, (len(paths) + size - 1) // size)
            n = int(cmd[2:]) if cmd[2:].strip().isdecimal() else 0
            n = min(n // size, total - 1) * size
            buttons = (
                [("新建项目", "创建项目 " + engine if engine else "新建项目")]
                if not n
                else []
            )
            for p, label in paths[n : n + size]:
                if sum(other == label for _, other in paths) > 1:
                    label = f"{label} · {p.parent}"
                buttons.append(
                    (
                        f"▸ {safe(label)} · {counts[p]} 个会话",
                        f"{prefix}项目会话 {n} 0 {p}",
                    )
                )
            if n:
                buttons.append(("上一页", f"{prefix}项目 {n - size}"))
            if n + size < len(paths):
                buttons.append(("下一页", f"{prefix}项目 {n + size}"))
            buttons.append(("工作台", "工作台"))
            return await send(
                f"选择项目 · {n // size + 1}/{total}",
                f"{ENG.get(engine, '全部 Agent')} · 点项目展开会话或新建对话。",
                buttons,
            )
        if cmd.startswith("选择 "):
            name = cmd[3:]
            return await send(
                "项目 · " + Path(name).name,
                "选择 Agent 或查看项目历史。",
                [
                    ("Codex", "新建 Codex " + name),
                    ("Claude", "新建 Claude " + name),
                    ("历史", "项目会话 0 0 " + name),
                ],
            )
        rows = await aio.to_thread(catalog)
        if cmd in ("最近", "最近会话", "历史", "历史会话") or cmd.startswith(
            ("搜索 ", "列表 ", "项目会话 ")
        ):
            start, q = 0, ""
            project = None
            if cmd.startswith("项目会话 "):
                parts = cmd.split(" ", 3)
                if len(parts) != 4 or not all(x.isdecimal() for x in parts[1:3]):
                    return await send("项目不可用", "请重新选择项目。")
                _, parent, offset, name = parts
                project = await aio.to_thread(resolve_project, name, agent)
                if not project:
                    return await send("项目不可用", "请重新选择项目。")
                start = int(offset)
            if cmd.startswith("搜索 "):
                q = cmd[3:].strip()
            if cmd.startswith("列表 "):
                num, _, q = cmd[3:].partition(" ")
                start = int(num) if num.isdecimal() else 0
                q = q.strip()
            engine = agent
            scope = ENG.get(engine, "全部 Agent")
            keys = [
                k
                for k, (_, p, t, _) in rows.items()
                if (not engine or k.startswith(engine))
                and (project is None or p == project)
                and q.casefold() in (p.name + " " + t).casefold()
            ]
            size = 10
            total = max(1, (len(keys) + size - 1) // size)
            start = min(start // size, total - 1) * size
            buttons = []
            back = secrets.token_hex(8)

            def page(index):
                if project:
                    return f"{prefix}项目会话 {parent} {index} {project}"
                return f"列表 {index} {q}"

            self.put("return:" + back, page(start))
            for i, k in enumerate(keys[start : start + size], 1):
                ts, p, t, _ = rows[k]
                title = safe(" ".join(t.split())) or "未命名会话"
                time_label = datetime.fromtimestamp(ts).strftime("%m/%d %H:%M")
                label = f"{title}\n{ENG[k[0]]} · {safe(context_name(p))[:20]} · {time_label}"
                self.put("num:" + str(i), k)
                buttons.append((label, f"查看 {k} 0 {back}"))
            for i in range(len(buttons) + 1, size + 1):
                self.put("num:" + str(i), "")
            if start:
                buttons.append(("上一页", page(start - size)))
            if start + size < len(keys):
                buttons.append(("下一页", page(start + size)))
            if project:
                if engine:
                    buttons.append(new_button(engine, project))
                    if project.parent == project_root(engine) and valid_project_name(
                        project.name
                    ):
                        buttons.append(
                            ("在桌面端打开项目", f"桌面项目 {engine} {project.name}")
                        )
                else:
                    buttons.append(("在项目中新建会话", f"选择 {project}"))
                buttons.append(("返回项目", f"{prefix}项目 {parent}"))
                return await send(
                    f"项目会话 · {project.name} · {start // size + 1}/{total}",
                    f"{scope} · 共 {len(keys)} 个会话。"
                    + ("点标题查看历史。" if keys else "可在下方新建对话。"),
                    buttons,
                )
            if not q:
                buttons.append(("按项目查看", "项目"))
            buttons.append(("工作台", "工作台"))
            heading = "搜索结果" if q else "最近会话"
            return await send(
                f"{heading} · {start // size + 1}/{total}",
                f"**{scope}** · 共 {len(keys)} 个会话，点标题查看历史消息。"
                if keys
                else f"**{scope}** · 没有匹配记录。可在工作台选择其他会话。",
                buttons,
                rich=True,
            )
        if cmd.startswith("新建 "):
            parts = cmd.split(" ", 2)
            if len(parts) != 3:
                return await send("请选择项目", "发送「查看项目列表」或「新建会话」。")
            _, engine, name = parts
            e = {"codex": "C", "claude": "A"}.get(engine.lower())
            p = (
                new_directory()
                if e and name == "--standalone"
                else await aio.to_thread(resolve_project, name, e)
            )
            if not p or not e:
                return await send("未找到项目", "发送「项目」选择。")
            target = e + "new" + secrets.token_hex(8)
            self.put("dir:" + target, str(p), 86400)
            label = ENG[e] + " · " + context_name(p)
            self.select(target, p)
            mode = (
                await aio.to_thread(desktop_policy, e, "", p) if p != TEST else ""
            ) or "只读"
            return await send(
                label,
                "已就绪，发第一条消息开始新会话。权限：" + mode,
                [new_button(e, p)],
                target=target,
            )
        if cmd.startswith("交接桌面 "):
            key = cmd.removeprefix("交接桌面 ")
            if not origin or key not in rows or not desktop_buttons(key):
                return await send(
                    "无法交接", "请从 Claude 原会话卡片点击桌面接续按钮。"
                )
            _, path, _, file = rows[key]
            if key in self.jobs or any(j["cwd"] == path for j in self.jobs.values()):
                return await send("项目忙", "请等待当前任务结束后再交接。")
            if not file.is_file() or file.stem != key[1:]:
                return await send("无法交接", "原会话已失效。")
            try:
                body = await open_claude_desktop(key[1:], path)
            except EngineError as exc:
                body = str(exc)
            except (TimeoutError, OSError):
                body = "未确认交接成功，请检查 Mac 上的 Claude。"
            return await send(
                "Claude · " + context_name(path), body, [HOME_BUTTON], target=key
            )
        if cmd.startswith("释放接管 "):
            request = self.transfers.pop(cmd.split()[-1], None) if origin else None
            if not request or request[0] < time.monotonic():
                return await send("接管已失效", "请重新进入会话，未发送消息。")
            _, key, path, worker, task = request
            if key not in rows or rows[key][1] != path or not rows[key][3].is_file():
                return await send("未接管", "原会话已变更。")
            if any(j["cwd"] == path for j in self.jobs.values()):
                return await send("项目忙", "请等待任务结束后重试。")
            if path != TEST and not await aio.to_thread(
                desktop_policy, "A", key[1:], path
            ):
                return await send(
                    "未接管", "无法核实 Claude 权限，未释放桌面进程。", [HOME_BUTTON]
                )
            try:
                await release_claude(key[1:], path, worker)
                check_claude_available(key[1:])
            except ClaudeAuthError as exc:
                return await self.login_blocked(key, exc)
            except (EngineError, OSError) as exc:
                return await send(
                    "未接管",
                    str(exc) if isinstance(exc, EngineError) else "无法释放目标进程。",
                    [("重新检查", "通知进入 " + key)],
                )
            if task is None:
                return await self.dispatch("通知进入 " + key, origin=origin)
            mode = await aio.to_thread(desktop_policy, "A", key[1:], path)
            self.select(key, path, policy=mode or ("Claude" if path == TEST else ""))
            return await self.submit(key, key, rows, task, False)
        if cmd.startswith(("查看 ", "继续 ", "进入会话 ", "通知进入 ", "本地接管 ")):
            parts = cmd.split()
            k = parts[1]
            if k.isdigit():
                k = self.get("num:" + k)
                if agent and not k.startswith(agent):
                    k = ""
            if k not in rows:
                return await send("会话不可用", "请重新打开最近会话。")
            ts, p, title, file = rows[k]
            label = ENG[k[0]] + " · " + context_name(p)
            policy = None
            local = parts[0] == "本地接管"
            notice = local or parts[0] == "通知进入"
            if notice:
                if not origin:
                    return await send("无法进入", "请点击会话卡片上的接管按钮。")
                try:
                    if local:
                        if not k.startswith("C") or self.get(
                            "local-project:" + origin
                        ) != k + ":" + str(p):
                            return await send(
                                "接管已失效", "请重新点击接管按钮。", [HOME_BUTTON]
                            )
                        self.put("local-project:" + origin, "", 0)
                        policy = LOCAL_PROJECT
                    elif k.startswith("A"):
                        if not await self.claude_ready(k):
                            return
                        try:
                            check_claude_available(k[1:])
                        except EngineError:
                            return await self.offer_release(k, p, title)
                        policy = await aio.to_thread(desktop_policy, "A", k[1:], p)
                        if not policy:
                            if p != TEST:
                                raise EngineError(
                                    "无法确认 Claude 桌面权限，请重新选择会话。"
                                )
                            policy = "Claude"
                    else:
                        _, policy = await aio.to_thread(desktop_history, k[1:], p)
                        if policy == "只读":
                            mid = await send(
                                label + " · 上一轮只读",
                                safe(title)[:100]
                                + "\n可在原会话申请项目写入，仅限当前项目。不会改变桌面权限。若桌面仍占用会话，任务不会提交。",
                                [("允许项目写入并接管", "本地接管 " + k), HOME_BUTTON],
                            )
                            if mid:
                                self.put("local-project:" + mid, k + ":" + str(p), 180)
                            return
                        if policy not in ("项目可写", "完整访问"):
                            raise EngineError(
                                "桌面会话的写入权限未确认。请先在 Codex 检查项目权限。"
                            )
                except (EngineError, OSError, sqlite3.Error) as err:
                    reason = (
                        str(err)
                        if isinstance(err, EngineError)
                        else "暂时无法核实桌面状态。"
                    )
                    return await send(
                        "未切换 · 保留当前对话",
                        reason,
                        [("重新尝试进入", "通知进入 " + k)],
                    )
            if parts[0] == "继续":
                self.select(k, p)
                return await send(
                    label,
                    "已切换，直接发消息即可继续。\n" + title,
                    [self.takeover_button(k), new_button(k[0], p), *desktop_buttons(k)],
                    target=k,
                )
            offset = min(5000, max(0, int(parts[2]))) if len(parts) > 2 else 0
            hist = await aio.to_thread(
                lambda: list(deque(messages(file, k[0]), maxlen=offset + 5))
            )
            if offset:
                hist = hist[:-offset]
            back = parts[3] if len(parts) > 3 else ""
            direct = notice or parts[0] == "进入会话"
            if direct:
                self.select(k, p, policy=policy)
                back = "board"
            active = back == "board" and (direct or current == k)
            buttons = (
                [("返回工作台", "工作台")]
                if active
                else [
                    ("继续对话", "继续 " + k),
                    ("返回列表", self.get("return:" + back) or "最近"),
                ]
            )
            if len(hist) > 4:
                buttons.append(("更早消息", f"查看 {k} {offset + 4} {back}"))
            if offset:
                buttons.append(("更新消息", f"查看 {k} {max(0, offset - 4)} {back}"))
            buttons.extend([self.takeover_button(k), side_button(k)])
            buttons.append(new_button(k[0], p))
            buttons.extend(desktop_buttons(k))
            preview = "\n\n---\n\n".join(
                "**"
                + w
                + "**\n"
                + rendering.pages(b, 720)[0]
                + ("… " if len(b) > 720 else "")
                for w, b in hist[-4:]
            )
            effective = self.access(k, p) if active else ""
            if active and not effective and p != TEST:
                effective = await aio.to_thread(desktop_policy, k[0], k[1:], p)
            return await send(
                label + " · " + datetime.fromtimestamp(ts).strftime("%m/%d %H:%M"),
                (
                    f"当前权限 · {effective}。发送任务时会重新核对。\n\n"
                    if effective in (*CLAUDE_MODES, FULL, "项目可写", "只读")
                    else "已接管 · 普通文件修改、编译、测试和 Bash 免确认。命令可能访问项目外文件和网络。切换、退出或闲置 30 分钟后结束接管。\n\n"
                    if active and self.access(k, p) == "Claude"
                    else "已接管 · 可写。直接发送任务，切换、退出或闲置 30 分钟后结束接管。\n\n"
                    if active and self.access(k, p)
                    else "已进入会话，直接发消息即可继续。\n\n"
                    if active
                    else ""
                )
                + "**"
                + (" ".join(title.split()) or "未命名会话")
                + "**\n\n"
                + (preview or "暂无可显示的历史消息。")
                + (
                    "\n\n完全访问可操作项目外文件、网络和插件。"
                    if effective in (FULL, "Claude · 完整访问")
                    else ""
                ),
                buttons,
                k,
                rich=True,
            )
        if reply and not target:
            return await send("引用已失效", "请重新选择会话。")
        write = False
        if cmd.startswith(("批准 ", "拒绝 ")):
            req = self.pending.pop(cmd.split()[1], None)
            if not req or req[0] < time.time():
                return await send("申请失效", "请重新申请。")
            if cmd.startswith("拒绝"):
                return await send("已拒绝", "没有执行。")
            _, target, cmd = req
            write = True
        if cmd.startswith("停止 "):
            job = next((j for j in self.jobs.values() if j["id"] == cmd[3:]), None)
            if job:
                job["task"].cancel()
            else:
                await send("任务已结束", "无需停止。")
            return
        if not target:
            return
        target = self.get("alias:" + target) or target
        if cmd == "停止":
            if target in self.jobs:
                self.jobs[target]["task"].cancel()
            else:
                await send("当前无任务", "发送「状态」查看。")
            return
        return await self.submit(target, current, rows, cmd, write)

    async def submit(self, target, current, rows, cmd, write):
        send = self.send
        e = target[0]
        if target[1:].startswith("new"):
            p = Path(self.get("dir:" + target))
            sid = ""
        elif target in rows:
            p = rows[target][1]
            sid = target[1:]
        else:
            return await send("会话已失效", "请重新选择会话。")
        if p not in await aio.to_thread(projects) or p.resolve() != p:
            return await send("项目不可用", "请重新选择。")
        if cmd == "文件" or cmd.startswith("取件 "):
            return await self.files(p, target, cmd)
        policy = self.access(target, p) if target == current else ""
        if target == current and p != TEST and policy != LOCAL_PROJECT:
            live = await aio.to_thread(desktop_policy, e, sid, p)
            if (policy in CLAUDE_MODES or policy == "Claude") and not live:
                self.select(target, p, policy="")
                return await send(
                    "桌面权限未确认", "本条未提交，请检查原会话。", [HOME_BUTTON]
                )
            if live in CLAUDE_MODES or (not policy and live in (FULL, "项目可写")):
                policy = live
        if policy and policy != LOCAL_PROJECT and e == "C" and sid:
            try:
                _, live = await aio.to_thread(desktop_history, sid, p)
            except (EngineError, OSError, sqlite3.Error):
                live = ""
            if live != policy:
                self.select(target, p, policy="")
                return await send(
                    "桌面权限已变化",
                    "本条消息未发送。请核对桌面权限后重新接管。",
                    [("重新接管（可写）", "通知进入 " + target), HOME_BUTTON],
                )
        if policy:
            write = policy != "Claude · 计划"
            cmd = cmd.removeprefix("修改 ")
        if target in self.jobs or any(
            j.get("sync_dest") == target or (j["cwd"] == p and (write or j["write"]))
            for j in self.jobs.values()
        ):
            return await send("项目忙", "请等当前任务结束或先停止。")
        label = ENG[e] + " · " + context_name(p)
        if e == "A" and not await self.claude_ready(target):
            return
        if e == "A" and sid:
            try:
                check_claude_available(sid)
            except EngineError:
                if target != current:
                    return await self.offer_release(
                        target, p, rows[target][2], cmd.removeprefix("修改 ")
                    )
                try:
                    await self.release_for_reply(target, p, rows[target][3], policy)
                except ClaudeAuthError as exc:
                    return await self.login_blocked(target, exc)
                except (EngineError, OSError) as exc:
                    reason = (
                        str(exc)
                        if isinstance(exc, EngineError)
                        else "无法确认桌面进程状态。"
                    )
                    return await send(
                        label + " · 未发送",
                        reason + " 消息未提交，请稍后重发。",
                        [side_button(target), HOME_BUTTON],
                    )
        if not write and cmd.startswith("修改 "):
            task = cmd.removeprefix("修改 ")
            if len(cmd) > 900:
                return await send(label, "写入申请最多 900 字，请精简后重试。")
            code = secrets.token_hex(4)
            self.pending = {k: v for k, v in self.pending.items() if v[0] > time.time()}
            self.pending[code] = (time.time() + 180, target, task)
            return await send(
                label,
                "允许本轮修改项目文件，可能覆盖或删除内容。请确认桌面没有并发编辑。3 分钟内回复「批准 "
                + code
                + "」或点击按钮。\n"
                + task[:900],
                [("拒绝", "拒绝 " + code), ("批准本轮", "批准 " + code)],
            )
        if target == current:
            self.put("focus", target)
            if policy:
                self.put("writable", target)
                self.put("takeover", policy)
        jid = secrets.token_hex(5)
        mid = await send(
            label,
            "已接收 · "
            + (
                policy
                if policy in CLAUDE_MODES or policy == FULL
                else "已接管 · 可写"
                if policy
                else "本轮允许写入"
                if write
                else "默认只读，桌面接续另行确认"
                if e == "C" and sid
                else "只读"
            )
            + " · "
            + cmd[:80],
            [HOME_BUTTON, ("停止", "停止 " + jid)],
            target,
        )
        self.start_job(target, e, sid, p, cmd, write, label, jid, mid, takeover=policy)

    async def restore_progress(self):
        # Only re-attach a reader. Never re-submit a prompt or restore an approval.
        saved = self.db.execute(
            "select id,value from routes where id like 'progress:%' and expiry>?",
            (time.time(),),
        ).fetchall()
        if not saved:
            return
        rows = await aio.to_thread(catalog)
        for route, value in saved:
            key = route.split(":", 1)[1]
            data = json.loads(value)
            if (
                not key.startswith("C")
                or key not in rows
                or self.get(data["mid"]) != key
            ):
                continue
            path = rows[key][1]
            if str(path) != data["cwd"]:
                continue
            self.start_job(
                key,
                "C",
                key[1:],
                path,
                "",
                True,
                "Codex · " + context_name(path),
                data["id"],
                data["mid"],
                resume=(rows[key][3], data),
            )

    def start_job(
        self,
        target,
        e,
        sid,
        p,
        cmd,
        write,
        label,
        jid,
        mid="",
        resume=None,
        takeover="",
    ):
        job = self.jobs[target] = dict(
            mid=mid,
            id=jid,
            cwd=p,
            label=label,
            stage="思考中",
            takeover=takeover,
            start=time.time(),
            write=write,
        )

        def reserve():
            if any(
                other is not job and other["cwd"] == p for other in self.jobs.values()
            ):
                raise EngineError("该项目还有其他任务，本轮未提交，请稍后重试。")
            job["write"] = True

        if resume:
            job.update(start=resume[1]["start"], desktop=True, resume=resume)

        def remember(client_id, offset):
            if mid:
                data = dict(
                    client_id=client_id,
                    offset=offset,
                    mid=job["mid"],
                    id=jid,
                    start=job["start"],
                    cwd=str(p),
                )
                self.put(
                    "progress:" + target,
                    json.dumps(data),
                    max(1, job["start"] + 1800 - time.time()),
                )

        job["target"] = target
        job["relay"] = lambda value: self.put("relay:" + value, "1", 86400)
        job["remember"] = remember
        job["reserve"] = reserve
        if e == "C" and sid and target == self.get("focus") and not takeover:

            def accept_takeover(policy):
                if self.get("focus") != target or self.get("dir:" + target) != str(p):
                    raise EngineError("当前会话已切换，未提交到桌面。")
                self.select(target, p, policy=policy)

            job["accept_takeover"] = accept_takeover

        if e == "A" and takeover == "Claude":
            job["claude_access"] = lambda: self.access(target, p) == "Claude"

        async def ask(question):
            if (
                question.get("native")
                and safe(question["question"]) != question["question"]
            ):
                return ["拒绝"]
            async with job["card_lock"]:
                return await self.decisions.ask(job, question)

        job["card_lock"] = aio.Lock()
        job["ask"] = ask
        job["task"] = aio.create_task(self.work(target, e, sid, p, cmd, write, job))

    async def show_result(
        self, mid, title, parts, dest, index=0, *, notice=False, side=None
    ):
        buttons = []
        if len(parts) > 1:
            if index:
                buttons.append(("上一页", f"结果页 {index - 1}"))
            if index + 1 < len(parts):
                buttons.append(("下一页", f"结果页 {index + 1}"))
        if title.endswith(" · 登录失效") and dest.startswith("A"):
            buttons.append(LOGIN_BUTTON)
        if side is None and dest and not dest[1:].startswith("new"):
            buttons.extend([self.takeover_button(dest), side_button(dest)])
        if not notice and side is None:
            buttons.extend(desktop_buttons(dest))
        buttons.append(HOME_BUTTON)
        suffix = f" · {index + 1}/{len(parts)}" if len(parts) > 1 else ""
        message = await self.send(
            title + suffix,
            parts[index],
            buttons,
            target="" if notice or side is not None else dest,
            footer="引用回复可继续追问 · 30 分钟内有效" if side is not None else "",
            rich=True,
            update=mid,
            edit_only=bool(mid),
        )
        if message and notice:
            self.put("notice-side:" + message, dest, 86400)
        if side is not None:
            self.remember_side(message, dest, side)
        if message and len(parts) > 1:
            now = time.monotonic()
            self.results = {k: v for k, v in self.results.items() if v[0] > now}
            expires = now + 1800
            self.results[message] = (expires, title, parts, dest, notice, side)

            def expire():
                if self.results.get(message, (None,))[0] == expires:
                    self.results.pop(message, None)

            aio.get_running_loop().call_later(1800, expire)

    async def progress_card(self, job, lines):
        elapsed = max(0, int(time.time() - job["start"]))
        status = f"{job['stage']} · 已运行 {elapsed} 秒"
        body = "\n\n".join([status, *lines])
        stop = "停止等待" if job.get("desktop") else "停止"
        return await self.send(
            job["label"],
            body,
            [HOME_BUTTON, (stop, "停止 " + job["id"])],
            update=job["mid"],
            edit_only=True,
        )

    async def work(self, key, e, sid, p, cmd, write, job):
        mid = job.get("mid", "")
        lines = deque(maxlen=3)
        done = aio.Event()

        def progress(text):
            text = safe(text).strip()
            if len(text) > 420:
                text = text[:419] + "…"
            if text and (not lines or lines[-1] != text):
                lines.append(text)

        job["progress"] = progress

        async def notify():
            previous = (job["stage"], ())
            updated = time.monotonic()
            while mid and not done.is_set():
                try:
                    await aio.wait_for(done.wait(), 1)
                    break
                except TimeoutError:
                    pass
                state = (job["stage"], tuple(lines))
                elapsed = time.monotonic() - updated
                if elapsed < (
                    PROGRESS_INTERVAL if state != previous else HEARTBEAT_INTERVAL
                ):
                    continue
                if job["stage"] == "等待选择":
                    continue
                async with job["card_lock"]:
                    if done.is_set():
                        break
                    if await self.progress_card(job, state[1]):
                        previous = state
                updated = time.monotonic()

        ticker = aio.create_task(notify())
        outcome = "执行失败"
        sync_note = ""
        dest = key
        try:
            if job.get("resume"):
                path, data = job["resume"]
                async with aio.timeout(max(0, job["start"] + 1800 - time.time())):
                    with path.open("rb") as stream:
                        stream.seek(data["offset"])
                        _, body = await desktop_result(
                            stream, sid, data["client_id"], job
                        )
            else:
                dest, body = await run(e, sid, p, cmd, write, job)
            if self.get("focus") == key:
                self.select(dest, p)
            if key != dest:
                self.put("alias:" + key, dest, 86400)
            self.put("label:" + dest, job["label"], 86400)
            outcome = "已完成"
            if e == "A" and p != TEST and desktop_buttons(dest) and self.sync_enabled():
                job["stage"] = "任务已完成，正在打开 Claude 桌面原会话"
                job["sync_dest"] = dest
                try:
                    async with aio.timeout(18):
                        await self.sync_claude(dest, p)
                except (Exception, aio.CancelledError) as error:
                    # Desktop availability must never turn a completed task into a failure.
                    print(
                        "Claude desktop sync unconfirmed",
                        type(error).__name__,
                        flush=True,
                    )
                    outcome += " · 桌面待确认"
                    sync_note = "\n\n---\n未确认桌面端已打开。可点「在 Claude 桌面端继续」重试，无需重发任务。"
                else:
                    outcome += " · 桌面已打开"
        except (TimeoutError, aio.CancelledError) as err:
            if job.get("withdrawn"):
                outcome = "已撤回"
                body = "本条消息已从桌面队列撤回。"
            elif job.get("desktop"):
                outcome = "已停止等待"
                body = "已停止等待桌面回复。任务可能仍在原会话排队或执行，请在桌面查看或停止，勿重复提交。"
            elif isinstance(err, TimeoutError):
                outcome = "已超时"
                body = "任务或选择已超时，已停止，未自动选择。"
            else:
                outcome = "已停止"
                body = "已停止，已有改动不会回滚。"
        except EngineError as err:
            if isinstance(err, ClaudeAuthError):
                self.clear_claude_access(key)
                outcome = "登录失效"
            if (
                job.get("takeover") == LOCAL_PROJECT
                and self.access(key, p) == LOCAL_PROJECT
            ):
                self.select(key, p, policy="")
            print("engine failure", safe(str(err)), flush=True)
            body = str(err)
        except Exception as err:
            print("engine failure", type(err).__name__, flush=True)
            body = "任务执行失败。请先检查会话记录，确认执行进度后再重试。"
        finally:
            done.set()
            self.db.execute("delete from routes where id=?", ("progress:" + key,))
            self.jobs.pop(key, None)
            # Drain any in-flight update before closing the progress card.
            await aio.gather(ticker, return_exceptions=True)
        if job.get("updates"):
            await aio.gather(*job["updates"], return_exceptions=True)
        body = safe(body)
        parts = rendering.pages(
            body[:16000]
            + ("\n\n… 余下内容请查看本机会话。" if len(body) > 16000 else "")
            + sync_note
        )
        self.put(
            "latest:" + self.chat,
            json.dumps([job["label"], parts, dest], ensure_ascii=False),
            86400,
        )
        mid = job.get("mid", "")
        if mid:
            elapsed = max(0, int(time.time() - job["start"]))
            await self.send(
                job["label"],
                f"{outcome} · 用时 {elapsed} 秒",
                [HOME_BUTTON],
                target=dest,
                update=mid,
                edit_only=True,
            )
        try:
            # The first page gets a new message ID. Navigation edits only that message.
            await self.show_result("", job["label"] + " · " + outcome, parts, dest)
        except (RuntimeError, ValueError, OSError, TimeoutError, KeyError):
            if not mid:
                raise
            await self.show_result(mid, job["label"] + " · " + outcome, parts, dest)

    async def files(self, p, target, cmd):
        if cmd == "文件":

            def scan():
                found = []
                for root, dirs, names in os.walk(p):
                    dirs[:] = [
                        x
                        for x in dirs
                        if not x.startswith(".")
                        and x not in ("node_modules", "Pods", "vendor")
                    ]
                    for name in names:
                        f = Path(root) / name
                        if name.startswith(".") or f.suffix.lower() not in (
                            ".apk",
                            ".dmg",
                            ".pdf",
                            ".png",
                            ".jpg",
                            ".ipa",
                        ):
                            continue
                        if f.is_symlink() or not f.is_file():
                            continue
                        stat = f.stat()
                        if 0 < stat.st_size < 100000000:
                            found.append((stat.st_mtime_ns, str(f), stat.st_size))
                return sorted(found, reverse=True)[:6]

            buttons = []
            lines = []
            for i, (stamp, path, size) in enumerate(await aio.to_thread(scan), 1):
                code = secrets.token_hex(8)
                self.put("file:" + code, json.dumps([stamp, path, size, str(p)]), 180)
                lines.append(
                    f"{i} · {Path(path).relative_to(p)} ({size / 1048576:.2f} MB)"
                )
                buttons.append((f"发送 {i}", "取件 " + code))
            return await self.send(
                "最近文件 · " + context_name(p),
                "点击即发送至本人私聊，3 分钟内有效。仅显示小于 100 MB 的最近 6 项。\n"
                + "\n".join(lines),
                buttons,
                target,
            )
        key = "file:" + cmd[3:]
        value = self.get(key)
        self.put(key, "")
        if not value:
            return await self.send("文件已过期", "请重新发送「文件」。")
        stamp, path, size, root = json.loads(value)
        f = Path(path)
        if str(p) != root or not f.resolve().is_relative_to(p) or f.resolve() != f:
            return await self.send("项目已切换", "请重新发送「文件」。")
        with tempfile.TemporaryDirectory(dir=BASE) as tmp:
            with f.open("rb") as src:
                st = os.fstat(src.fileno())
                if (st.st_mtime_ns, st.st_size) != (stamp, size) or st.st_nlink != 1:
                    return await self.send("文件已变化", "请重新发送「文件」。")
                with (Path(tmp) / f.name).open("wb") as dst:
                    await aio.to_thread(shutil.copyfileobj, src, dst)
            try:
                await review.upload(self, Path(tmp) / f.name, target)
            except (OSError, RuntimeError, TimeoutError, ValueError, KeyError):
                await self.send("发送失败", "请检查应用文件上传权限或文件大小。")


async def listen(bot, key):
    while True:
        p = await aio.create_subprocess_exec(
            "lark-cli",
            "event",
            "consume",
            key,
            stdin=aio.subprocess.PIPE,
            stdout=aio.subprocess.PIPE,
            limit=8 * 1024 * 1024,
        )
        try:
            async for line in p.stdout:
                try:
                    async with bot.lock:
                        await bot.event(json.loads(line))
                except Exception as err:
                    print("event failure", type(err).__name__, flush=True)
        finally:
            if p.returncode is None:
                p.terminate()
            await p.wait()
        await aio.sleep(10)


async def main():
    status = await cli("auth", "status", "--json")
    if status["appId"] != (BASE / "app_id").read_text().strip():
        raise RuntimeError("Unexpected Lark application")
    bot = Pilot()
    await bot.restore_progress()
    first = aio.create_task(listen(bot, "im.message.receive_v1"))
    await aio.sleep(2)
    await aio.gather(
        first, listen(bot, "card.action.trigger"), desktop_alerts.monitor(bot, HOME)
    )


if __name__ == "__main__":
    aio.run(main())
