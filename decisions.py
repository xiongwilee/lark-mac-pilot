"""Owner-only question routing. Futures belong to live processes, never to chat focus."""

import asyncio as aio
import secrets
import time
from contextlib import suppress

import rendering


class Decisions:
    def __init__(self, bot):
        self.bot = bot
        self.live = {}

    def render(self, x):
        q = x["q"]
        key = x["key"]
        prefix = "决策 " + key + " "
        question = rendering.pages(q["question"], 1800)
        lines = [question[0] + ("…（内容较长，已截取）" if len(question) > 1 else "")]
        buttons = []
        for i, opt in enumerate(x["options"], 1):
            choice = str(i)
            label = opt["label"]
            desc = opt.get("description", "")
            if not q.get("enumerated"):
                lines.append(
                    f"**{i} · {label[:120].replace('**', '')}**"
                    + (f"\n{desc[:200]}" if desc else "")
                )
            mark = "✓ " if choice in x["selected"] else ""
            buttons.append(
                (
                    mark
                    + choice
                    + " "
                    + (label[:23] + ("…" if len(label) > 23 else "")).replace("**", ""),
                    prefix + choice,
                )
            )
        if q.get("multiSelect"):
            lines.append("可多选，点选后提交。")
            buttons.append(("提交所选", prefix + "ok"))
        if q.get("buttonsOnly"):
            lines.append("请点击下方按钮选择。")
        elif not q.get("approval"):
            lines.append("引用本卡回复自定义内容，或发「回答 " + key + " 内容」。")
            buttons.append(("选择窗口截图", "选择画面"))
        else:
            lines.append(
                "仅允许本次命令。命令可能访问项目外文件或网络，请核对后确认。"
                if q.get("shell")
                else "仅限本次文件操作。请点击按钮确认。"
            )
        buttons.append(("停止任务", prefix + "stop"))
        lines.append(
            "任务 "
            + x["job"]["id"][:6]
            + " · "
            + time.strftime("%H:%M", time.localtime(x["until"]))
            + " 前有效"
        )
        return "\n\n".join(lines), buttons

    async def show(self, x, new=False):
        body, buttons = self.render(x)
        mid = await self.bot.send(
            x["job"]["label"] + " · 等你选择",
            body,
            buttons,
            update="" if new else x.get("mid", x["job"].get("mid", "")),
            target=x["job"].get("target", ""),
            rich=True,
        )
        if mid:
            x["mid"] = mid
            if x["job"].get("mid"):
                x["job"]["mid"] = mid
            self.bot.put("question:" + mid, x["key"], 86400)

    async def ask(self, job, q):
        if q.get("isSecret"):
            raise ValueError("secret question")
        options = q.get("options") or []
        if q.get("approval"):
            options = [dict(label="拒绝"), dict(label="允许一次")]
        key = secrets.token_hex(4)
        fut = aio.get_running_loop().create_future()
        before = job["stage"]
        job["stage"] = "等待选择"
        until = min(
            job["start"] + 1800, time.time() + (180 if q.get("approval") else 900)
        )
        x = dict(
            key=key,
            future=fut,
            job=job,
            q=q,
            options=options,
            selected=set(),
            until=until,
        )
        self.live[key] = x
        try:
            await self.show(x)
            result = await aio.wait_for(fut, max(0, until - time.time()))
            return result
        finally:
            self.live.pop(key, None)
            job["stage"] = before
            if x.get("mid"):
                done = fut.done() and not fut.cancelled()
                values = "、".join(fut.result()) if done else ""
                status = "已选择" if done else "已失效"

                async def close():
                    with suppress(Exception):
                        await self.bot.send(
                            job["label"] + " · " + status,
                            rendering.pages(q["question"], 900)[0]
                            + ("\n\n" + values[:480] if done else ""),
                            [(status, "")],
                            update=x["mid"],
                            rich=True,
                        )

                if job.get("mid") == x["mid"]:
                    self.bot.put("question:" + x["mid"], "")
                    if done:
                        with suppress(Exception):
                            await self.bot.progress_card(
                                job, ["已选择 · " + values[:320]]
                            )
                else:
                    job.setdefault("updates", []).append(aio.create_task(close()))

    async def route(self, cmd, reply, origin):
        send = self.bot.send
        if cmd in ("等待我回答", "待决策", "待选择") and not reply:
            items = [x for x in self.live.values() if not x["future"].done()]
            if not items:
                await send(
                    "等待我回答",
                    "目前没有问题。Codex 或 Claude 需要你选择时，问题会出现在这里。",
                )
            else:
                await send(
                    "等待我回答 · " + str(len(items)),
                    "点问题查看选项，回答后对应任务会继续。",
                    [
                        (
                            f"{x['job']['label']} · {x['q']['question'][:36]}",
                            "决策 " + x["key"] + " show",
                        )
                        for x in items
                    ],
                    rich=True,
                )
            return True
        key = self.bot.get("question:" + reply) if reply else ""
        action = ""
        answer = ""
        if key:
            answer = cmd
        elif cmd.startswith("回答 "):
            key, _, answer = cmd[3:].strip().partition(" ")
        elif cmd.startswith("决策 ") and origin:
            key, _, action = cmd[3:].partition(" ")
        else:
            return False
        x = self.live.get(key)
        if not x or x["future"].done() or time.time() >= x["until"]:
            await send("问题已失效", "发送「等待我回答」查看仍在等待的问题。")
            return True
        if action == "show":
            old = x.get("mid")
            await self.show(x, new=True)
            if old and old != x["mid"]:
                with suppress(Exception):
                    await send(
                        x["job"]["label"] + " · 已重新打开",
                        "请使用最新的问题卡片。",
                        [("已移至新卡", "")],
                        update=old,
                    )
            return True
        if action and origin != x.get("mid"):
            return True
        if action == "stop":
            x["job"]["task"].cancel()
            return True
        options = x["options"]
        if answer:
            if x["q"].get("buttonsOnly"):
                await send("请选择会话", "请点击原卡片上的选项。")
                return True
            if x["q"].get("approval"):
                await send("需要点击授权按钮", "请使用原卡片确认或拒绝。")
                return True
            if answer.isdecimal() and 1 <= int(answer) <= len(options):
                answer = options[int(answer) - 1]["label"]
            if len(answer) > 3000:
                await send("回答过长", "请将回答控制在 3000 字以内。")
                return True
            values = [answer]
        elif action.isdecimal() and 1 <= int(action) <= len(options):
            if x["q"].get("multiSelect"):
                x["selected"].symmetric_difference_update([action])
                await self.show(x)
                return True
            values = [options[int(action) - 1]["label"]]
        elif action == "ok" and x["selected"]:
            values = [
                v["label"] for i, v in enumerate(options, 1) if str(i) in x["selected"]
            ]
        else:
            await send("尚未选择", "请选择一个选项或引用问题回复。")
            return True
        x["future"].set_result(values)
        return True
