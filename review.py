"""On-demand, single-target screenshots for authenticated Mac Pilot chats."""

import asyncio as aio
import json
import re
import secrets
import shutil
import uuid
from datetime import datetime
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".mac-pilot"
CAPTURE = HOME / "Applications/Mac Pilot Capture.app"
ADB = HOME / "Library/Android/sdk/platform-tools/adb"


async def call(*args, cwd=None, timeout=18):
    proc = await aio.create_subprocess_exec(
        *args, cwd=cwd, stdout=aio.subprocess.PIPE, stderr=aio.subprocess.DEVNULL
    )
    try:
        data, _ = await aio.wait_for(proc.communicate(), timeout)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError("command failed")
    return data


async def mac(folder, target=None):
    if target is not None:
        (folder / "target.json").write_text(json.dumps(target))
    await call("/usr/bin/open", "-n", "-g", "-W", CAPTURE, "--args", folder.name)
    status = (folder / "status").read_text()
    if status == "ok" and target is None:
        return json.loads((folder / "list.json").read_text())
    return status


async def devices(folder):
    sources = []
    try:
        data = json.loads(
            await call(
                "/usr/bin/xcrun", "simctl", "list", "devices", "booted", "--json"
            )
        )
        for group in data["devices"].values():
            for d in group:
                if d["state"] == "Booted":
                    sources.append(["iOS", d["name"], d["udid"]])
    except (OSError, ValueError, RuntimeError, TimeoutError):
        pass
    try:
        data = await call(ADB, "devices")
        for serial in re.findall(r"^(emulator-\d+)\s+device\s*$", data.decode(), re.M):
            sources.append(["Android", serial, serial])
    except (OSError, RuntimeError, TimeoutError):
        pass
    try:
        windows = await mac(folder)
    except (OSError, RuntimeError, TimeoutError, ValueError):
        windows = "error"
    if isinstance(windows, list):
        for w in windows:
            name = w["app"] + (" · " + w["title"] if w["title"] else "")
            sources.append(["Mac", name, w])
        return sources, ""
    return sources, (
        "Mac 窗口需在系统设置中允许 Mac Pilot Capture 录屏。"
        if windows == "permission"
        else "暂时无法读取 Mac 窗口。"
    )


async def upload(bot, path, target):
    image = (
        path.suffix.lower() in (".png", ".jpg", ".jpeg")
        and path.stat().st_size < 10_000_000
    )
    result = json.loads(
        await call(
            "lark-cli",
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--chat-id",
            bot.chat,
            "--image" if image else "--file",
            "./" + path.name,
            "--idempotency-key",
            secrets.token_hex(12),
            cwd=path.parent,
            timeout=75,
        )
    )
    if not result.get("ok"):
        raise RuntimeError("upload failed")
    if target:
        bot.put(result["data"]["message_id"], target, 86400)
    return image


async def review(bot, cmd, target, redact):
    folder = BASE / str(uuid.uuid4()).upper()
    folder.mkdir(mode=0o700)
    try:
        if cmd in ("全屏截图", "截全屏"):
            token = secrets.token_hex(12)
            bot.put(
                "shot:" + token,
                json.dumps(["Mac", "整个主屏幕", "main-display", target]),
                300,
            )
            cmd = "截取 " + token
        if cmd.startswith("截取 "):
            key = "shot:" + cmd[3:]
            value = bot.get(key)
            if not value:
                return await bot.send(
                    "选择已过期", "请重新选择窗口。", [("选择窗口截图", "选择画面")]
                )
            kind, name, source, focus = json.loads(value)
            path = folder / "shot.png"
            if kind == "iOS":
                await call(
                    "/usr/bin/xcrun",
                    "simctl",
                    "io",
                    source,
                    "screenshot",
                    "--type=png",
                    path,
                )
            elif kind == "Android":
                path.write_bytes(
                    await call(ADB, "-s", source, "exec-out", "screencap", "-p")
                )
            elif kind == "Mac":
                if await mac(folder, source) != "ok":
                    if source == "main-display":
                        return await bot.send(
                            "主屏幕不可用",
                            "请确认 Mac 已解锁且 Mac Pilot Capture 有录屏权限。",
                        )
                    return await bot.send(
                        "窗口不可用",
                        "窗口内容标题、可见性或权限已变化，请重新选择。",
                        [("选择窗口截图", "选择画面")],
                    )
            with path.open("rb") as f:
                header = f.read(24)
            if len(header) != 24 or not header.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError()
            w, h = [int.from_bytes(header[i : i + 4], "big") for i in (16, 20)]
            stamp = datetime.now().strftime("%H:%M:%S")
            inline = await upload(bot, path, focus)
            bot.put(key, value, 300)
            return await bot.send(
                f"{kind} · {w} × {h}",
                redact(name)[:80]
                + f"\n{stamp} · "
                + ("点图放大" if inline else "大图以原文件发送")
                + " · 5 分钟内可重截",
                [("重新截图", cmd), ("选择窗口截图", "选择画面")],
                focus,
            )
        sources, hint = await devices(folder)
        query = cmd.partition(" ")[2].strip()
        page = 0
        if cmd.startswith("截图页 "):
            page, query = json.loads(bot.get("page:" + query) or '[0,""]')
        items = [
            s for s in sources if query.casefold() in (s[0] + " " + s[1]).casefold()
        ]
        size = 10
        page = min(page, max(0, (len(items) - 1) // size * size))
        buttons = [("整个主屏幕 · 默认", "全屏截图")] if not hint else []
        seen = {}
        for kind, name, source in items[page : page + size]:
            token = secrets.token_hex(12)
            bot.put("shot:" + token, json.dumps([kind, name, source, target]), 300)
            label = kind + " · " + redact(" ".join(name.split()))
            if len(label) > 38:
                label = label[:24] + "…" + label[-12:]
            seen[label] = seen.get(label, 0) + 1
            if seen[label] > 1:
                label += f" ({seen[label]})"
            buttons.append((label, "截取 " + token))

        def navigate(label, offset):
            token = secrets.token_hex(12)
            bot.put("page:" + token, json.dumps([offset, query]), 300)
            buttons.append((label, "截图页 " + token))

        if page:
            navigate("上一页", page - size)
        if page + size < len(items):
            navigate("下一页", page + size)
        buttons.append(("刷新列表", "选择画面"))
        body = "点名称直接截图。全屏包含可见窗口和通知。"
        if not items:
            body += "\n暂无匹配窗口或模拟器。"
        if hint:
            body += "\n" + hint
        return await bot.send(
            f"选择窗口截图 · {page // size + 1}/{max(1, (len(items) + size - 1) // size)}",
            body,
            buttons,
            rich=True,
        )
    except (OSError, TimeoutError, RuntimeError, ValueError, KeyError):
        await bot.send(
            "未能完成截图",
            "请检查目标是否仍在运行及 Lark 图片权限。",
            [("刷新列表", "选择画面")],
        )
    finally:
        shutil.rmtree(folder, ignore_errors=True)
