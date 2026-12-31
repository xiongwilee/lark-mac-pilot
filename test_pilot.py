import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pilot


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        (base / "owner").write_text("owner")
        (base / "chat").write_text("chat")
        self.enterContext(patch.object(pilot, "BASE", base))
        self.enterContext(patch.object(pilot, "HOME", base))
        self.enterContext(patch.object(pilot, "TEST", base / "test"))
        pilot.TEST.mkdir()
        self.login = self.enterContext(patch.object(pilot, "check_claude_login"))
        self.bot = pilot.Pilot()
        self.addCleanup(self.bot.db.close)
        self.bot.send = AsyncMock()
        self.event = dict(
            type="im.message.receive_v1",
            chat_id="chat",
            chat_type="p2p",
            sender_id="owner",
            sender_type="user",
            timestamp=str(int(time.time() * 1000)),
            message_type="text",
            message_id="mid",
            content="工作台",
        )

    async def test_side_during_busy_task_and_quoted_followup(self):
        file = pilot.TEST / "history.jsonl"
        file.touch()
        for key, command in (("A1", "/btw 为什么"), ("C1", "／SIDE 为什么")):
            self.bot.select(key, pilot.TEST, policy="active")
            self.bot.put("latest:chat", "keep")
            self.bot.jobs[key] = {"cwd": pilot.TEST, "write": True}
            self.bot.send.return_value = "reply" + key
            with (
                patch.object(
                    pilot, "catalog", return_value={key: (1, pilot.TEST, "Title", file)}
                ),
                patch.object(pilot, "messages", return_value=[("我", "背景")]),
                patch.object(pilot, "side_answer", return_value="答案") as side,
                patch.object(pilot, "check_claude_available") as check,
                patch.object(pilot, "run") as main,
            ):
                await self.bot.event(
                    {**self.event, "message_id": key, "content": command}
                )
                await self.bot.side_tasks[key]
                side.assert_awaited_once_with(key[0], [("我", "背景")], "为什么")
                self.assertEqual(self.bot.access(key, pilot.TEST), "active")
                self.bot.select("Cother", pilot.TEST)
                await self.bot.event(
                    {
                        **self.event,
                        "message_id": "follow" + key,
                        "reply_to": "reply" + key,
                        "content": "再说一下",
                    }
                )
                await self.bot.side_tasks[key]
                self.assertEqual(
                    side.await_args.args[1][-2:],
                    [("我", "为什么"), (pilot.ENG[key[0]], "答案")],
                )
                self.assertEqual(self.bot.get("focus"), "Cother")
                self.assertEqual(self.bot.get("latest:chat"), "keep")
                self.assertTrue(self.bot.jobs[key]["write"])
                main.assert_not_called()
                check.assert_not_called()

    async def test_side_notice_and_release_are_exclusive(self):
        self.bot.select("Cother", pilot.TEST)
        file = pilot.TEST / "history.jsonl"
        file.write_text('{"type":"user","message":{"content":"可见消息"}}\n')
        self.bot.send.return_value = "card"
        with (
            patch.object(
                pilot, "catalog", return_value={"A1": (1, pilot.TEST, "Title", file)}
            ),
            patch.object(pilot, "idle_desktop_session", return_value=(123, "start", 1)),
            patch.object(pilot, "release_claude") as release,
            patch.object(pilot, "side_answer", return_value="答案") as side,
        ):
            await self.bot.offer_release("A1", pilot.TEST, "Title", "为什么")
            buttons = dict(self.bot.send.await_args.args[2])
            await self.bot.dispatch(buttons["只追问，不释放"], origin="card")
            await self.bot.side_tasks["A1"]
            side.assert_awaited_once_with("A", [("我", "可见消息")], "为什么")
            await self.bot.dispatch(buttons["释放并发送"], origin="card")
            release.assert_not_called()
            self.bot.send.return_value = "notice"
            await self.bot.show_result("", "通知", ["内容"], "A1", notice=True)
            action = dict(self.bot.send.await_args.args[2])["只追问"]
            self.bot.send.return_value = "ask"
            await self.bot.dispatch(action, origin="notice")
            await self.bot.dispatch("问题", reply="ask")
            await self.bot.side_tasks["A1"]
            await self.bot.dispatch("/btw 为什么", reply="notice")
            await self.bot.side_tasks["A1"]
            self.assertEqual(side.await_count, 3)
            self.assertEqual(self.bot.get("focus"), "Cother")
            await self.bot.dispatch("/btw 为什么", reply="expired")
            self.assertFalse(self.bot.side_tasks)
            self.assertEqual(self.bot.send.await_args.args[0], "无法追问")

    def test_side_context_limits_and_worker_isolation(self):
        import engines

        with patch.object(
            pilot,
            "messages",
            return_value=[("我", "x" * 5000)] * 30
            + [("Claude", "token: secret-value")],
        ):
            context = pilot.side_history(None, "A")
            self.assertLessEqual(sum(len(s) for _, s in context), 24000)
            self.assertNotIn("secret-value", str(context))
        for e in ("A", "C"):
            cmd = engines.side_command(e)
            self.assertNotIn("--resume", cmd)
            self.assertIn(
                "--no-session-persistence" if e == "A" else "--ephemeral", cmd
            )
            if e == "A":
                self.assertEqual(cmd[cmd.index("--tools") + 1], "")
            else:
                self.assertIn("read-only", cmd)
                self.assertIn("shell_tool", cmd)

    async def test_identity(self):
        for field, value in [
            ("sender_id", "other"),
            ("chat_id", "other"),
            ("chat_type", "group"),
            ("timestamp", "1"),
            ("sender_type", "bot"),
        ]:
            await self.bot.event({**self.event, field: value})
        self.bot.send.assert_not_called()
        await self.bot.event(self.event)
        await self.bot.event(self.event)
        self.bot.send.assert_awaited_once()

    async def test_card(self):
        event = dict(
            type="card.action.trigger",
            chat_id="chat",
            operator_id="owner",
            timestamp=str(int(time.time() * 1000000)),
            message_id="m",
            event_id="e",
            action_value='{"pilot":"x"}',
        )
        self.bot.put("m:x", "工作台", -1)
        await self.bot.event(event)
        self.bot.put("m:x", "工作台")
        await self.bot.event({**event, "operator_id": "other"})
        await self.bot.event({**event, "message_id": "other"})
        self.bot.send.assert_not_called()
        await self.bot.event(event)
        self.bot.send.assert_awaited_once()

    async def test_notifications_keep_focus_until_click_then_stay_writable(self):
        for k in ("C1", "A1"):
            self.bot.select("Cprevious", pilot.TEST)
            self.bot.put("latest:chat", "previous")
            self.bot.set_alerts(True)
            self.bot.send.return_value = "notification"
            self.bot.send.reset_mock()
            with (
                patch.object(
                    pilot, "catalog", return_value={k: (1, pilot.TEST, "Title", None)}
                ),
                patch.object(pilot, "desktop_history", return_value=(None, "项目可写")),
                patch.object(pilot, "check_claude_available"),
                patch.object(pilot, "messages", return_value=[]),
                patch.object(
                    pilot, "run", new_callable=AsyncMock, return_value=(k, "done")
                ) as run,
            ):
                await self.bot.desktop_notice(k, "event", "已完成", ())
                await self.bot.desktop_notice(k, "event", "已完成", ())
                self.bot.send.assert_awaited_once()
                self.assertFalse(self.bot.send.await_args.kwargs.get("target"))
                self.assertEqual(self.bot.get("focus"), "Cprevious")
                self.assertEqual(self.bot.get("latest:chat"), "previous")
                cmd = self.bot.send.await_args.args[2][0][1]
                await self.bot.dispatch(cmd, origin="notification")
                self.assertEqual(self.bot.get("focus"), k)
                await self.bot.dispatch("更新文档")
                self.assertFalse(self.bot.pending)
                await self.bot.jobs[k]["task"]
                self.assertEqual(
                    run.await_args.args[:5], (k[0], "1", pilot.TEST, "更新文档", True)
                )
                self.assertEqual(self.bot.get("writable"), k)
                await self.bot.dispatch("进入会话 " + k)
                await self.bot.dispatch("继续修改")
                await self.bot.jobs[k]["task"]
                self.assertEqual(run.await_count, 2)
                self.assertTrue(run.await_args.args[4])
                self.assertTrue(run.await_args.args[5]["takeover"])
                self.bot.select("Cprevious", pilot.TEST)
                self.assertFalse(self.bot.get("writable"))

    async def test_notice_does_not_take_over_busy_or_readonly(self):
        self.bot.select("Cprevious", pilot.TEST)
        with (
            patch.object(
                pilot,
                "catalog",
                return_value={k: (1, pilot.TEST, "Title", None) for k in ("A1", "C1")},
            ),
            patch.object(pilot, "desktop_history", return_value=(None, "只读")),
            patch.object(
                pilot, "check_claude_available", side_effect=pilot.EngineError("busy")
            ),
        ):
            for k in ("A1", "C1"):
                await self.bot.dispatch("通知进入 " + k, origin="m")
                self.assertEqual(self.bot.get("focus"), "Cprevious")
                self.assertFalse(self.bot.get("writable"))

    async def test_disabled_and_relay_notifications(self):
        self.bot.put("relay:client", "1")
        with patch.object(pilot, "catalog") as catalog:
            await self.bot.desktop_notice("C1", "turn", "已完成", ())
            self.bot.set_alerts(True)
            await self.bot.desktop_notice("C1", "turn", "已完成", ("turn", "client"))
            catalog.assert_not_called()
        self.bot.send.assert_not_called()
        await self.bot.dispatch(pilot.shortcut("/notify off"))
        self.assertFalse(self.bot.alerts_enabled())

    async def test_readonly_takeover_from_board_and_shortcut(self):
        import engines

        self.bot.select("C1", pilot.TEST)
        self.bot.send.return_value = "confirm"
        rows = {"C1": (1, pilot.TEST, "Title", None)}
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(pilot, "desktop_history", return_value=(None, "只读")),
            patch.object(pilot, "messages", return_value=[]),
            patch.object(
                pilot, "run", new_callable=AsyncMock, return_value=("C1", "ok")
            ) as run,
        ):
            for route in ("工作台", pilot.shortcut("/takeover")):
                await self.bot.dispatch(route)
                button = dict(self.bot.send.await_args.args[2])["接管当前会话（可写）"]
                self.assertEqual(button, "通知进入 C1")
            await self.bot.dispatch(button, origin="board")
            self.assertFalse(self.bot.get("writable"))
            action = dict(self.bot.send.await_args.args[2])["允许项目写入并接管"]
            await self.bot.dispatch(action, origin="other-card")
            self.assertFalse(self.bot.get("writable"))
            await self.bot.dispatch(action, origin="confirm")
            self.assertEqual(self.bot.access("C1", pilot.TEST), engines.LOCAL_PROJECT)
            await self.bot.dispatch("更新文档")
            await self.bot.jobs["C1"]["task"]
            self.assertEqual(
                run.await_args.args[:5], ("C", "1", pilot.TEST, "更新文档", True)
            )
            self.assertIn(("已接管 · 可写", ""), self.bot.send.await_args.args[2])
            await self.bot.dispatch("退出")
            await self.bot.dispatch(action, origin="confirm")
            self.assertFalse(self.bot.get("writable"))

    async def test_local_takeover_cannot_queue_in_desktop(self):
        import engines

        with patch.object(engines, "queue_rpc") as queue:
            with self.assertRaisesRegex(engines.EngineError, "未向桌面排队"):
                await engines.desktop_turn(
                    None, "1", pilot.TEST, "test", {"takeover": engines.LOCAL_PROJECT}
                )
            queue.assert_not_called()

    def test_desktop_identity_versioned_install(self):
        import json
        import os

        import engines

        home = pilot.BASE
        root = home / "Library/Application Support/Claude"
        sessions = home / ".claude/sessions"
        sessions.mkdir(parents=True)
        stamp = "Thu Dec 24 22:28:46 2026"
        item = dict(
            pid=55,
            sessionId="sid",
            kind="interactive",
            status="idle",
            statusUpdatedAt=1,
            cwd=str(pilot.TEST),
            pidDomain="darwin",
            entrypoint="claude-desktop",
            version="2.1.358",
            procStart=stamp,
        )
        (sessions / "55.json").write_text(json.dumps(item))
        parent = "/Applications/Claude.app/Contents/Helpers/disclaimer"

        def check(binary, start=stamp, launcher=parent, **kwargs):
            info = f"{os.getuid()} 54 {start} {binary}"
            with patch.object(
                engines.subprocess, "check_output", side_effect=[info, launcher]
            ):
                return engines.idle_desktop_session("sid", pilot.TEST, **kwargs)

        with (
            patch.object(Path, "home", return_value=home),
            patch.object(engines.os, "kill") as probe,
        ):
            for folder in (
                "claude-code-fixed/a",
                "claude-code/2.1.358/2e91923ba1d1",
                "claude-code/2.1.357/2e91923ba1d1",
                "claude-code/2.1.358/fake",
            ):
                binary = root / folder / "claude.app/Contents/MacOS/claude"
                binary.parent.mkdir(parents=True)
                binary.touch(mode=0o700)
                if folder in (
                    "claude-code-fixed/a",
                    "claude-code/2.1.358/2e91923ba1d1",
                ):
                    record = sessions / "55.json"
                    record.write_text(json.dumps(dict(item, statusUpdatedAt=100000)))
                    with (
                        patch.object(engines.time, "time", side_effect=[100.1, 103.2]),
                        patch.object(engines.time, "sleep") as sleep,
                    ):
                        self.assertEqual(
                            check(binary, wait_for_stable=True), (55, stamp, 100000)
                        )
                        sleep.assert_called_once()
                    for status in ("running", "waiting", "unknown"):
                        record.write_text(json.dumps(dict(item, status=status)))
                        with (
                            patch.object(engines.time, "sleep") as sleep,
                            self.assertRaises(engines.EngineError),
                        ):
                            check(binary, wait_for_stable=True)
                        sleep.assert_not_called()
                    record.write_text(json.dumps(item))
                    self.assertEqual(check(binary), (55, stamp, 1))
                    with self.assertRaises(engines.EngineError):
                        check(binary, launcher="/tmp/disclaimer")
                    with self.assertRaises(engines.EngineError):
                        check(binary, start="Thu Dec 24 22:28:47 2026")
                    binary.unlink()
                    binary.symlink_to("/bin/sh")
                with self.assertRaises(engines.EngineError):
                    check(binary)
            self.assertTrue(all(c.args == (55, 0) for c in probe.call_args_list))

    def test_claude_login_requires_explicit_success(self):
        import subprocess

        import engines

        with patch.object(engines.subprocess, "run") as run:
            for status, output in [
                (1, b'{"loggedIn":false}'),
                (0, b'{"loggedIn":"true"}'),
                (1, b'{"loggedIn":true}'),
                (0, b"private-data"),
            ]:
                run.return_value = subprocess.CompletedProcess([], status, output)
                with self.assertRaises(engines.ClaudeAuthError) as failure:
                    engines.check_claude_login()
                self.assertNotIn("private-data", str(failure.exception))
            run.return_value = subprocess.CompletedProcess([], 0, b'{"loggedIn":true}')
            engines.check_claude_login()
            self.assertEqual(
                run.call_args.args[0], ["claude", "auth", "status", "--json"]
            )
            self.assertEqual(run.call_args.kwargs["env"], engines.engine_env())
            run.side_effect = subprocess.TimeoutExpired("claude", 5)
            with self.assertRaisesRegex(engines.ClaudeAuthError, "超时"):
                engines.check_claude_login()

    async def test_expired_login_blocks_takeover_and_new_tasks(self):
        import engines

        self.login.side_effect = engines.ClaudeAuthError(engines.CLAUDE_LOGIN)
        self.bot.select("Cprevious", pilot.TEST, policy="项目可写")
        with (
            patch.object(
                pilot, "catalog", return_value={"A1": (1, pilot.TEST, "Title", None)}
            ),
            patch.object(pilot, "idle_desktop_session") as idle,
            patch.object(pilot, "release_claude") as release,
            patch.object(pilot, "run") as run,
        ):
            await self.bot.dispatch("通知进入 A1", origin="notice")
            self.assertEqual(self.bot.access("Cprevious", pilot.TEST), "项目可写")
            self.assertIn("claude auth login", self.bot.send.await_args.args[1])
            retry = dict(self.bot.send.await_args.args[2])["重新检查登录"]
            self.bot.select("A1", pilot.TEST, policy="Claude")
            await self.bot.dispatch("更新文档")
            self.assertFalse(self.bot.access("A1", pilot.TEST))
            await self.bot.dispatch("新建 Claude test")
            await self.bot.dispatch("新任务")
            self.assertIn("未提交消息", self.bot.send.await_args.args[1])
            self.login.side_effect = None
            await self.bot.dispatch(retry, origin="status")
            self.assertIn("已登录", self.bot.send.await_args.args[0])
            self.assertFalse(self.bot.jobs)
            idle.assert_not_called()
            release.assert_not_called()
            run.assert_not_called()

    async def test_expired_login_after_release_offer_never_signals_worker(self):
        import engines

        file = pilot.TEST / "history.jsonl"
        file.touch()
        self.bot.select("Cprevious", pilot.TEST, policy="项目可写")
        worker = (123, "start", 1)
        with (
            patch.object(
                pilot, "catalog", return_value={"A1": (1, pilot.TEST, "Title", file)}
            ),
            patch.object(pilot, "idle_desktop_session", return_value=worker),
            patch.object(engines, "idle_desktop_session", return_value=worker),
            patch.object(
                engines,
                "check_claude_login",
                side_effect=engines.ClaudeAuthError(engines.CLAUDE_LOGIN),
            ),
            patch.object(engines.os, "kill") as kill,
            patch.object(pilot, "run") as run,
        ):
            await self.bot.offer_release("A1", pilot.TEST, "Title", "task")
            cmd = dict(self.bot.send.await_args.args[2])["释放并发送"]
            await self.bot.dispatch(cmd, origin="card")
            self.assertIn("未释放桌面进程", self.bot.send.await_args.args[1])
            self.assertEqual(self.bot.access("Cprevious", pilot.TEST), "项目可写")
            await self.bot.dispatch(cmd, origin="card")
            self.assertIn("已失效", self.bot.send.await_args.args[0])
            kill.assert_not_called()
            run.assert_not_called()

    async def test_claude_errors_are_actionable_without_raw_output(self):
        import engines

        for event, expected in [
            (
                dict(
                    type="assistant",
                    error="authentication_failed",
                    message=dict(content=[dict(type="text", text="private-data")]),
                ),
                "claude auth login",
            ),
            (
                dict(
                    type="result",
                    is_error=True,
                    result="Failed to authenticate: this login reached its time limit",
                ),
                "claude auth login",
            ),
            (dict(type="result", is_error=True, result="rate_limit"), "请求受限"),
            (dict(type="result", is_error=True, result="billing_error"), "额度"),
            (dict(type="result", is_error=True, result="connection_error"), "连接失败"),
            (dict(type="result", is_error=True, result="permission_error"), "权限"),
            (dict(type="result", subtype="error_during_execution"), "未识别"),
        ]:

            async def events(proc):
                yield {**event, "errors": ["private-data"]}

            with (
                patch.object(engines, "receive", events),
                patch.object(engines, "put"),
                patch.object(engines, "report") as report,
            ):
                with self.assertRaisesRegex(engines.EngineError, expected) as failure:
                    await engines.claude(None, "a", pilot.TEST, "hello", False, {})
                self.assertNotIn("private-data", str(failure.exception))
                report.assert_not_called()

    async def test_claude_runtime_auth_failure_revokes_only_matching_grant(self):
        import engines

        self.bot.select("A1", pilot.TEST, policy="Claude")
        with patch.object(
            pilot, "run", side_effect=engines.ClaudeAuthError(engines.CLAUDE_LOGIN)
        ):
            self.bot.start_job(
                "A1",
                "A",
                "1",
                pilot.TEST,
                "task",
                True,
                "Claude",
                "job",
                "mid",
                takeover="Claude",
            )
            await self.bot.jobs["A1"]["task"]
        self.assertEqual(self.bot.get("focus"), "A1")
        self.assertFalse(self.bot.access("A1", pilot.TEST))
        self.assertIn("登录失效", self.bot.send.await_args.args[0])
        self.assertIn(pilot.LOGIN_BUTTON, self.bot.send.await_args.args[2])
        self.assertIn("claude auth login", self.bot.send.await_args.args[1])

    async def test_claude_auto_release_and_send_once(self):
        key = "Atest"
        file = pilot.BASE / "test.jsonl"
        file.touch()
        self.bot.select(key, pilot.BASE)
        event = {**self.event, "content": "更新文档"}
        with (
            patch.object(pilot, "projects", return_value={pilot.BASE: "Project"}),
            patch.object(
                pilot, "catalog", return_value={key: (1, pilot.BASE, "Title", file)}
            ),
            patch.object(pilot, "desktop_policy", return_value="Claude · Auto"),
            patch.object(
                pilot,
                "check_claude_available",
                side_effect=[pilot.EngineError("busy"), None],
            ),
            patch.object(
                pilot, "idle_desktop_session", return_value=(123, "start", 1)
            ) as idle,
            patch.object(pilot, "release_claude", new_callable=AsyncMock) as release,
            patch.object(
                pilot, "run", new_callable=AsyncMock, return_value=(key, "ok")
            ) as run,
        ):
            await self.bot.event(event)
            await self.bot.jobs[key]["task"]
            await self.bot.event(event)
            idle.assert_called_once_with("test", pilot.BASE, wait_for_stable=True)
            release.assert_awaited_once_with("test", pilot.BASE, (123, "start", 1))
            run.assert_awaited_once()
            self.assertEqual(
                run.await_args.args[:5], ("A", "test", pilot.BASE, "更新文档", True)
            )
            self.assertEqual(run.await_args.args[5]["takeover"], "Claude · Auto")
            self.assertNotIn("释放并发送", str(self.bot.send.await_args_list))

    async def test_claude_auto_release_refuses_busy_or_permission_change(self):
        key = "Atest"
        file = pilot.BASE / "test.jsonl"
        file.touch()
        self.bot.select(key, pilot.BASE)
        with (
            patch.object(pilot, "projects", return_value={pilot.BASE: "Project"}),
            patch.object(
                pilot, "catalog", return_value={key: (1, pilot.BASE, "Title", file)}
            ),
            patch.object(
                pilot,
                "desktop_policy",
                side_effect=["Claude · Auto", "Claude · Auto", "Claude · 计划"],
            ),
            patch.object(
                pilot, "check_claude_available", side_effect=pilot.EngineError("busy")
            ),
            patch.object(
                pilot,
                "idle_desktop_session",
                side_effect=[pilot.EngineError("正在执行"), (123, "start", 1)],
            ),
            patch.object(pilot, "release_claude", new_callable=AsyncMock) as release,
        ):
            for reason in ("正在执行", "权限已变化"):
                await self.bot.dispatch("更新文档")
                self.assertIn(reason, self.bot.send.await_args.args[1])
                self.assertEqual(self.bot.get("focus"), key)
                self.assertFalse(self.bot.jobs)
                release.assert_not_called()

    async def test_claude_other_session_requires_release_button(self):
        key = "Atest"
        file = pilot.TEST / "test.jsonl"
        file.touch()
        self.bot.select("Cother", pilot.TEST)
        self.bot.put("other-card", key)
        with (
            patch.object(
                pilot, "catalog", return_value={key: (1, pilot.TEST, "Title", file)}
            ),
            patch.object(
                pilot,
                "check_claude_available",
                side_effect=[pilot.EngineError("busy"), None, None],
            ),
            patch.object(pilot, "idle_desktop_session", return_value=(123, "start", 1)),
            patch.object(pilot, "release_claude", new_callable=AsyncMock) as release,
            patch.object(
                pilot, "run", new_callable=AsyncMock, return_value=(key, "ok")
            ) as run,
        ):
            await self.bot.dispatch("更新文档", reply="other-card")
            cmd = dict(self.bot.send.await_args.args[2])["释放并发送"]
            release.assert_not_called()
            run.assert_not_called()
            await self.bot.dispatch(cmd, origin="card")
            await self.bot.jobs[key]["task"]
            await self.bot.dispatch(cmd, origin="card")
            release.assert_awaited_once_with("test", pilot.TEST, (123, "start", 1))
            run.assert_awaited_once()
            self.assertEqual(
                run.await_args.args[:5], ("A", "test", pilot.TEST, "更新文档", True)
            )

    async def test_claude_release_refuses_changed_worker(self):
        import engines

        with (
            patch.object(
                engines, "idle_desktop_session", return_value=(123, "start", 2)
            ),
            patch.object(engines.os, "kill") as kill,
        ):
            with self.assertRaises(engines.EngineError):
                await engines.release_claude("test", pilot.TEST, (123, "start", 1))
            kill.assert_not_called()

    def test_permissions_from_desktop_records(self):
        import json
        import sqlite3

        import engines

        account = "12345678-1234-1234-1234-123456789012"
        sid = "23456789-1234-1234-1234-123456789012"
        base = pilot.BASE / "Library/Application Support/Claude"
        sessions = base / "claude-code-sessions" / account / "profile"
        sessions.mkdir(parents=True)
        (base / "config.json").write_text(
            json.dumps({"bootSideSessions": {"accountUuid": account}})
        )
        file = sessions / "local_example.json"
        with patch.object(Path, "home", return_value=pilot.BASE):
            for mode, cli in [
                ("auto", "auto"),
                ("acceptEdits", "acceptEdits"),
                ("default", "manual"),
                ("plan", "plan"),
                ("bypassPermissions", "bypassPermissions"),
            ]:
                file.write_text(
                    json.dumps(
                        dict(
                            cliSessionId=sid,
                            sessionId=file.stem,
                            cwd=str(pilot.TEST),
                            permissionMode=mode,
                        )
                    )
                )
                policy = engines.desktop_policy("A", sid, pilot.TEST)
                args = engines.command("A", sid, True, policy=policy)
                self.assertEqual(args[args.index("--permission-mode") + 1], cli)
                self.assertNotIn("--restricted", args)
                self.assertFalse(engines.desktop_policy("A", sid, pilot.BASE))
            self.assertNotIn("bypassPermissions", engines.side_command("A"))
            self.assertEqual(
                engines.desktop_policy("A", "", pilot.TEST), "Claude · 手动"
            )
            base = pilot.BASE / ".codex"
            base.mkdir()
            db = sqlite3.connect(base / ".codex-global-state.sqlite")
            self.addCleanup(db.close)
            db.execute("create table settings(key,value)")
            db.execute(
                "insert into settings values(?,?)",
                (
                    "permission-selection-by-host-id:local",
                    json.dumps({"kind": "agent-mode", "agentMode": "full-access"}),
                ),
            )
            db.commit()
            self.assertEqual(engines.desktop_policy("C", "", pilot.TEST), engines.FULL)
            self.assertFalse(engines.desktop_policy("C", "missing", pilot.TEST))

    async def test_codex_desktop_policy_on_start_resume_and_turn(self):
        import engines

        async def events(proc):
            yield {"id": 1, "result": {}}
            yield {"id": 2, "result": {"thread": {"id": "original"}}}
            yield {
                "method": "turn/completed",
                "params": {"turn": {"status": "completed"}},
            }

        for sid in ("", "original"):
            for grant, write, sandbox, kind in [
                (engines.FULL, True, "danger-full-access", "dangerFullAccess"),
                (engines.LOCAL_PROJECT, True, "workspace-write", "workspaceWrite"),
                ("", False, "read-only", "readOnly"),
            ]:
                with (
                    patch.object(engines, "receive", events),
                    patch.object(engines, "put") as put,
                ):
                    await engines.codex(
                        None, sid, pilot.TEST, "hello", write, {"takeover": grant}
                    )
                    requests = {
                        c.args[1]["method"]: c.args[1].get("params")
                        for c in put.await_args_list
                    }
                    self.assertEqual(
                        requests["thread/resume" if sid else "thread/start"]["sandbox"],
                        sandbox,
                    )
                    self.assertEqual(
                        requests["turn/start"]["sandboxPolicy"]["type"], kind
                    )
                    if grant == engines.FULL:
                        self.assertEqual(
                            requests["turn/start"]["sandboxPolicy"],
                            {"type": "dangerFullAccess"},
                        )

    async def test_no_full_access_after_downgrade(self):
        import engines

        with (
            patch.object(engines, "desktop_policy", return_value="只读"),
            patch.object(engines.aio, "create_subprocess_exec") as spawn,
        ):
            with self.assertRaisesRegex(engines.EngineError, "权限已变化"):
                await engines.turn(
                    "C", "1", pilot.TEST, "test", True, dict(takeover=engines.FULL)
                )
            spawn.assert_not_called()

    async def test_focused_session_uses_desktop_permission(self):
        for key, policy in [
            ("Cnew1", pilot.FULL),
            ("C1", pilot.FULL),
            ("A1", "Claude · Auto"),
            ("A1", "Claude · 计划"),
        ]:
            self.bot.select(key, pilot.BASE, policy="")
            rows = {key: (1, pilot.BASE, "test", None)}
            with (
                patch.object(pilot, "projects", return_value={pilot.BASE: "project"}),
                patch.object(pilot, "desktop_policy", return_value=policy),
                patch.object(pilot, "desktop_history", return_value=(None, policy)),
                patch.object(pilot, "check_claude_available"),
                patch.object(self.bot, "start_job") as start,
            ):
                await self.bot.submit(key, key, rows, "hello", False)
                self.assertEqual(start.call_args.kwargs["takeover"], policy)
                self.assertEqual(start.call_args.args[5], policy != "Claude · 计划")
                self.assertIn(policy, self.bot.send.await_args.args[1])

    async def test_desktop_takeover_confirms_once(self):
        import engines

        log = pilot.TEST / "test.jsonl"
        log.touch()
        job = dict(ask=AsyncMock(return_value=["接管并继续（可写）"]))
        policies = []
        job["accept_takeover"] = policies.append
        with (
            patch.object(
                engines, "desktop_history", return_value=(log, "项目可写")
            ) as history,
            patch.object(
                engines,
                "queue_rpc",
                new_callable=AsyncMock,
                return_value={"queuedSubmission": {"id": "q"}},
            ) as queue,
            patch.object(
                engines,
                "desktop_result",
                new_callable=AsyncMock,
                return_value=("orig", "done"),
            ),
        ):
            for prompt in ("first", "second"):
                await engines.desktop_turn(None, "orig", pilot.TEST, prompt, job)
            job["ask"].assert_awaited_once()
            self.assertEqual(policies, ["项目可写"])
            history.return_value = (log, "完整访问")
            with self.assertRaises(engines.EngineError):
                await engines.desktop_turn(None, "orig", pilot.TEST, "third", job)
            self.assertEqual(queue.await_count, 2)

    async def test_write(self):
        with (
            patch.object(pilot, "catalog", return_value={}),
            patch.object(pilot, "run", new_callable=AsyncMock) as run,
        ):
            await self.bot.dispatch("新建 Codex test")
            await self.bot.dispatch("修改 example")
            code = next(iter(self.bot.pending))
            run.assert_not_called()
            await self.bot.dispatch("拒绝 " + code)
            await self.bot.dispatch("批准 " + code)
            run.assert_not_called()
            await self.bot.dispatch("修改 example")
            code = next(iter(self.bot.pending))
            run.return_value = ("Ctest", "ok")
            await self.bot.dispatch("批准 " + code)
            await next(iter(self.bot.jobs.values()))["task"]
            await self.bot.dispatch("批准 " + code)
            run.assert_awaited_once()
            self.assertTrue(run.await_args.args[4])

    def test_redact(self):
        self.assertNotIn("secret123", pilot.safe("password=secret123"))

    async def test_reply(self):
        self.bot.put("focus", "C123")
        await self.bot.dispatch("hello", "not-known")
        self.assertEqual(self.bot.send.await_args.args[0], "引用已失效")

    async def test_switch_restores_session(self):
        self.bot.put("board", "m")
        with patch.object(pilot, "catalog", return_value={}):
            await self.bot.dispatch("新建 Claude test")
            before = self.bot.get("focus")
            await self.bot.dispatch("切换到 Codex", origin="m")
            self.assertTrue(self.bot.get("focus").startswith("C"))
            self.assertEqual(self.bot.send.await_args.kwargs["update"], "m")
            await self.bot.dispatch("切换到 Claude", origin="m")
            self.assertEqual(self.bot.get("focus"), before)
            self.assertIn("当前 · Claude", self.bot.send.await_args.args[1])
            self.assertTrue(
                pilot.card("a", "b", [("当前 Claude", "")])["elements"][1]["actions"][
                    0
                ]["disabled"]
            )

    async def test_expired_screenshot(self):
        with (
            patch.object(pilot.review, "BASE", pilot.BASE),
            patch.object(pilot.review, "call", new_callable=AsyncMock) as run,
        ):
            await self.bot.dispatch("截取 unknown")
            run.assert_not_called()
            self.assertEqual(self.bot.send.await_args.args[0], "选择已过期")

    async def test_changed_window(self):
        with (
            patch.object(pilot.review, "BASE", pilot.BASE),
            patch.object(
                pilot.review, "mac", new_callable=AsyncMock, return_value="changed"
            ),
            patch.object(pilot.review, "upload", new_callable=AsyncMock) as upload,
        ):
            self.bot.put("shot:x", '["Mac","Window",{},""]')
            await self.bot.dispatch("截取 x")
            upload.assert_not_called()
            self.assertEqual(self.bot.send.await_args.args[0], "窗口不可用")

    async def test_parallel_decisions(self):
        import asyncio
        import time

        self.bot.send.side_effect = lambda title, *a, **kw: kw.get("update") or title[0]
        jobs = [dict(start=time.time(), stage="run", label=e, id=e) for e in ("C", "A")]
        question = dict(question="Pick", options=[dict(label="one"), dict(label="two")])
        tasks = [
            asyncio.create_task(
                self.bot.decisions.ask(j, dict(question, multiSelect=j["id"] == "A"))
            )
            for j in jobs
        ]
        await asyncio.sleep(0)

        async def press(mid, value):
            code = self.bot.get("question:" + mid)
            await self.bot.decisions.route("决策 " + code + " " + value, "", mid)

        await press("A", "2")
        await press("C", "1")
        await press("C", "2")
        await press("A", "1")
        await press("A", "ok")
        self.assertEqual(
            await asyncio.wait_for(asyncio.gather(*tasks), 1), [["one"], ["one", "two"]]
        )
        self.assertFalse(self.bot.decisions.live)
        self.assertEqual(jobs[0]["stage"], "run")

    async def test_question_reply_is_not_command(self):
        import asyncio
        import time

        self.bot.send.return_value = "q"
        job = dict(start=time.time(), stage="run", label="C", id="X")
        task = asyncio.create_task(self.bot.decisions.ask(job, dict(question="Pick")))
        await asyncio.sleep(0)
        await self.bot.event({**self.event, "reply_to": "q", "content": "修改 hello"})
        self.assertEqual(await asyncio.wait_for(task, 1), ["修改 hello"])
        self.assertFalse(self.bot.pending)

    async def test_approval_not_free_text(self):
        import asyncio
        import time

        self.bot.send.return_value = "q"
        job = dict(start=time.time(), stage="run", label="C", id="X")
        task = asyncio.create_task(
            self.bot.decisions.ask(job, dict(question="Write", approval=True))
        )
        await asyncio.sleep(0)
        await self.bot.decisions.route("允许一次", "q", "")
        self.assertFalse(task.done())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.bot.decisions.live)

    async def test_expire(self):
        import time

        self.bot.send.return_value = "m"
        job = dict(start=time.time() - 1801, stage="run", label="C", id="X")
        with self.assertRaises(TimeoutError):
            await self.bot.decisions.ask(job, dict(question="Pick"))
        self.assertFalse(self.bot.decisions.live)
        self.assertEqual(job["stage"], "run")

    async def test_reopen(self):
        import asyncio
        import time

        self.bot.send.side_effect = ["old", "new", "old", "new"]
        job = dict(start=time.time(), stage="run", label="C", id="X")
        task = asyncio.create_task(
            self.bot.decisions.ask(
                job, dict(question="Pick", options=[dict(label="X")])
            )
        )
        await asyncio.sleep(0)
        key = self.bot.get("question:old")
        await self.bot.decisions.route("决策 " + key + " show", "", "menu")
        await self.bot.decisions.route("决策 " + key + " 1", "", "old")
        self.assertFalse(task.done())
        await self.bot.decisions.route("决策 " + key + " 1", "", "new")
        self.assertEqual(await asyncio.wait_for(task, 1), ["X"])

    async def test_auto_sync_first_turn_and_reply_use_same_claude_session(self):
        sid = "12345678-1234-1234-1234-123456789012"
        dest = "A" + sid
        file = pilot.BASE / (sid + ".jsonl")
        file.touch()
        rows = {dest: (100, pilot.BASE, "Title", file)}
        self.bot.select("Anew", pilot.BASE)
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(pilot, "open_claude_desktop") as handoff,
            patch.object(pilot, "run", return_value=(dest, "完成内容")) as run,
        ):
            for key in ("Anew", dest):
                self.bot.start_job(
                    key,
                    "A",
                    "" if key == "Anew" else sid,
                    pilot.BASE,
                    "问题",
                    False,
                    "Claude",
                    "job",
                    "mid",
                )
                await self.bot.jobs[key]["task"]
                self.assertEqual(self.bot.get("focus"), dest)
                self.assertIn("桌面已打开", self.bot.send.await_args.args[0])
                self.assertEqual(self.bot.send.await_args.args[1], "完成内容")
                handoff.assert_awaited_with(sid, pilot.BASE)
            self.assertEqual(handoff.await_count, 2)
            self.assertEqual(run.await_count, 2)
            await self.bot.dispatch(pilot.shortcut("/sync off"))
            self.assertFalse(self.bot.sync_enabled())
            self.bot.start_job(
                dest, "A", sid, pilot.BASE, "再问", False, "Claude", "job", "mid"
            )
            await self.bot.jobs[dest]["task"]
            self.assertEqual(handoff.await_count, 2)
            await self.bot.dispatch(pilot.shortcut("/sync on"))
            self.assertTrue(self.bot.sync_enabled())
            handoff.side_effect = TimeoutError
            self.bot.start_job(
                dest, "A", sid, pilot.BASE, "再问", False, "Claude", "job", "mid"
            )
            await self.bot.jobs[dest]["task"]
            args = self.bot.send.await_args.args
            self.assertIn("已完成 · 桌面待确认", args[0])
            self.assertIn("完成内容", args[1])
            self.assertIn("无需重发任务", args[1])
            self.assertEqual(run.await_count, 4)
            run.side_effect = pilot.EngineError("failed")
            self.bot.start_job(
                dest, "A", sid, pilot.BASE, "再问", False, "Claude", "job", "mid"
            )
            await self.bot.jobs[dest]["task"]
            self.assertEqual(handoff.await_count, 3)

    async def test_auto_sync_rejects_mismatched_project_or_transcript(self):
        sid = "12345678-1234-1234-1234-123456789012"
        file = pilot.BASE / (sid + ".jsonl")
        file.touch()
        rows = {"A" + sid: (1, pilot.BASE, "Title", file)}
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(pilot, "open_claude_desktop") as handoff,
        ):
            with self.assertRaises(pilot.EngineError):
                await self.bot.sync_claude("A" + sid, pilot.TEST)
            file.unlink()
            with self.assertRaises(pilot.EngineError):
                await self.bot.sync_claude("A" + sid, pilot.BASE)
            handoff.assert_not_awaited()

    async def test_sync_launch_resumes_without_prompt_or_fork(self):
        import engines

        sid = "12345678-1234-1234-1234-123456789012"
        with (
            patch.object(engines, "claude_owner", side_effect=["", "桌面端"]),
            patch.object(engines, "launch_desktop", return_value=0) as launch,
        ):
            await engines.open_claude_desktop(sid, pilot.TEST)
            launch.assert_awaited_once_with(
                pilot.TEST, "claude", "--desktop", "--resume", sid
            )

    async def test_desktop_handoff_target_and_busy(self):
        sid = "12345678-1234-1234-1234-123456789012"
        key = "A" + sid
        file = pilot.TEST / (sid + ".jsonl")
        file.touch()
        rows = {key: (100, pilot.TEST, "title", file)}
        self.bot.select("Cnew", pilot.TEST)
        await self.bot.show_result("", "Claude", ["done"], key)
        cmd = dict(self.bot.send.await_args.args[2])["在 Claude 桌面端继续"]
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(
                pilot, "open_claude_desktop", new_callable=AsyncMock
            ) as handoff,
        ):
            await self.bot.dispatch(cmd)
            self.bot.jobs[key] = {"cwd": pilot.TEST}
            await self.bot.dispatch(cmd, origin="card")
            self.bot.jobs.clear()
            handoff.assert_not_awaited()
            await self.bot.dispatch(cmd, origin="card")
            handoff.assert_awaited_once_with(sid, pilot.TEST)
            self.assertEqual(self.bot.get("focus"), "Cnew")
            file.unlink()
            await self.bot.dispatch(cmd, origin="card")
            self.assertEqual(handoff.await_count, 1)
        self.assertFalse(pilot.desktop_buttons("C" + sid))
        self.assertFalse(pilot.desktop_buttons("Anew"))

    async def test_desktop_handoff_live_owner(self):
        import json
        import os

        import engines

        sid = "12345678-1234-1234-1234-123456789012"
        sessions = pilot.BASE / ".claude/sessions"
        sessions.mkdir(parents=True)
        file = sessions / f"{os.getpid()}.json"
        file.write_text(
            json.dumps(dict(sessionId=sid, entrypoint="claude-desktop", status="idle"))
        )
        with (
            patch.object(Path, "home", return_value=pilot.BASE),
            patch.object(engines.aio, "create_subprocess_exec") as spawn,
        ):
            self.assertIn("已在", await engines.open_claude_desktop(sid, pilot.TEST))
            with self.assertRaisesRegex(engines.EngineError, "未发送"):
                await engines.turn("A", sid, pilot.TEST, "hello", False, {})
            spawn.assert_not_called()
            file.unlink()
            self.assertEqual(engines.claude_owner(sid), "")

    async def test_claude_takeover_scopes_automatic_edits(self):
        import engines

        self.bot.select("A1", pilot.TEST, policy="Claude")
        ask = AsyncMock(return_value=["拒绝"])
        job = dict(
            takeover="Claude",
            claude_access=lambda: self.bot.access("A1", pilot.TEST) == "Claude",
            ask=ask,
        )

        async def edit(name, **args):
            req = dict(
                tool_name="Edit", input={"file_path": str(pilot.TEST / name)}, **args
            )
            return await engines.approve_edit(pilot.TEST, job, req)

        self.assertTrue(await edit("Sources/App.swift"))
        self.assertTrue(await edit("tests/test_app.py"))
        self.assertFalse(await edit("../outside"))
        (pilot.TEST / "outside").symlink_to(pilot.BASE)
        self.assertFalse(await edit("outside/test.txt"))
        ask.assert_not_called()
        for name in [
            ".env",
            ".git/config",
            ".claude/settings.json",
            "CLAUDE.md",
            "signing.key",
        ]:
            self.assertFalse(await edit(name))
        self.assertFalse(await edit("source.py", server_policy_ask_only=True))
        self.assertEqual(ask.await_count, 6)
        self.bot.select("A2", pilot.TEST, policy="Claude")
        self.assertFalse(await edit("Sources/App.swift"))
        self.assertEqual(ask.await_count, 7)
        job["takeover"] = ""
        self.assertFalse(await edit("ordinary.txt"))

    async def test_claude_bash_automatic_only_for_live_takeover(self):
        import json

        import engines

        for sid, write, active in [
            ("", True, True),
            ("1", False, True),
            ("1", True, False),
        ]:
            args = engines.command("A", sid, write, takeover=active)
            self.assertNotIn("Bash", args[args.index("--tools") + 1])
        args = engines.command("A", "1", True, takeover=True)
        self.assertIn("--restricted", args)
        self.assertIn("Bash", args[args.index("--tools") + 1])
        self.assertEqual(
            json.loads(args[args.index("--settings") + 1])["permissions"]["ask"],
            ["Bash"],
        )
        ask = AsyncMock()
        job = dict(takeover="Claude", claude_access=lambda: True, ask=ask)

        async def events(proc):
            for n, cmd in enumerate(
                ("swift build", "swift test", "printf hello", "swift test")
            ):
                if n == 3:
                    job["claude_access"] = lambda: False
                yield dict(
                    type="control_request",
                    request_id=str(n),
                    request=dict(
                        subtype="can_use_tool",
                        tool_name="Bash",
                        input=dict(command=cmd),
                    ),
                )
            yield dict(type="result", session_id="1", result="done")

        for write, policy in [(True, "Claude"), (False, "Claude"), (True, "")]:
            job.update(takeover=policy, claude_access=lambda: True)
            with (
                patch.object(engines, "receive", events),
                patch.object(engines, "put") as put,
            ):
                await engines.claude(None, "1", pilot.TEST, "build", write, job)
                responses = [
                    call.args[1]["response"]["response"]["behavior"]
                    for call in put.await_args_list[1:]
                ]
                self.assertEqual(
                    responses, ["allow" if write and policy else "deny"] * 3 + ["deny"]
                )
                ask.assert_not_called()

    async def test_claude_changed_id_stops(self):
        import engines

        async def receive(proc):
            yield dict(type="system", subtype="init", session_id="other")

        with (
            patch.object(engines, "receive", receive),
            patch.object(engines, "put", new_callable=AsyncMock),
        ):
            with self.assertRaisesRegex(engines.EngineError, "其他会话"):
                await engines.claude(None, "original", pilot.TEST, "hello", False, {})

    async def test_prose_fallback(self):
        import engines

        self.assertIsNone(engines.text_question("完成\n1. One\n2. Two"))
        self.assertIsNone(
            engines.text_question(
                "操作步骤\n1. 安装\n2. 打开\n这与你想实现的目标不同。"
            )
        )
        with patch.object(engines, "turn", new_callable=AsyncMock) as turn:
            turn.side_effect = [
                ("Cunique", "请选择\nA. One\nB. Two"),
                ("Cunique", "done"),
            ]
            result = await engines.run(
                "C",
                "",
                pilot.TEST,
                "ask",
                False,
                dict(ask=AsyncMock(return_value=["B Two"])),
            )
            self.assertEqual(result, ("Cunique", "done"))
            self.assertEqual(turn.await_args.args[1], "unique")
            self.assertIn("B Two", turn.await_args.args[3])

    def test_long_markdown(self):
        from rendering import pages

        text = "```swift\n" + "let x = 123\n" * 680 + "```"
        parts = pages(text)
        self.assertGreater(len(parts), 1)
        self.assertEqual(sum(p.count("let x") for p in parts), 680)
        for part in parts:
            self.assertTrue(part.startswith("```swift") and part.endswith("```"))
            self.assertLessEqual(len(part), 3200)
        table = "| 项 | 结果 |\n|---|---|\n" + "| abc | ok |\n" * 600
        parts = pages(table)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(p.startswith("| 项 | 结果 |") for p in parts))
        self.assertEqual(sum(p.count("abc") for p in parts), 600)

    async def test_rich_result(self):
        import json

        from rendering import SAMPLE, pages

        with patch.object(
            pilot,
            "cli",
            new_callable=AsyncMock,
            return_value={"data": {"message_id": "m"}},
        ) as api:
            await self.bot.__class__.send(
                self.bot, "Codex", pages(SAMPLE)[0], target="C1", rich=True
            )
            card = json.loads(api.await_args.kwargs["body"])
            self.assertEqual(card["schema"], "2.0")
            self.assertIn("**建议**", card["body"]["elements"][0]["content"])
            self.assertEqual(self.bot.get("m"), "C1")

    async def test_choice_fallback(self):
        import json

        with patch.object(
            pilot,
            "cli",
            new_callable=AsyncMock,
            side_effect=[RuntimeError(), {"data": {"message_id": "m"}}],
        ) as api:
            await self.bot.__class__.send(
                self.bot, "Claude", "选择", [("选项", "ok")], rich=True
            )
            fallback = json.loads(api.await_args.kwargs["body"])
            code = fallback["elements"][-1]["actions"][0]["value"]["pilot"]
            self.assertEqual(self.bot.get("m:" + code), "ok")

    def test_disabled_rich_button(self):
        from rendering import rich_card

        card = rich_card("标题", "<at id=all></at>", [("已选择", "")])
        self.assertTrue(
            card["body"]["elements"][-1]["columns"][0]["elements"][0]["disabled"]
        )
        self.assertNotIn("<at", card["body"]["elements"][0]["content"])

    def test_no_positional_blue(self):
        elements = pilot.card("工作台", "说明", [(str(i), "nonce") for i in range(9)])[
            "elements"
        ]
        self.assertTrue(
            all(b["type"] == "default" for row in elements[1:] for b in row["actions"])
        )

    async def test_default_screen_and_legacy_picker(self):
        with patch.object(pilot.review, "review", new_callable=AsyncMock) as review:
            await self.bot.dispatch("截图")
            self.assertEqual(review.await_args.args[1], "全屏截图")
            await self.bot.dispatch("截图", origin="old-card")
            self.assertEqual(review.await_args.args[1], "选择画面")

    async def test_window_pages(self):
        import json

        windows = [["Mac", f"App {i}", dict(id=i)] for i in range(22)]
        with (
            patch.object(pilot.review, "BASE", pilot.BASE),
            patch.object(
                pilot.review,
                "devices",
                new_callable=AsyncMock,
                return_value=(windows, ""),
            ),
        ):
            await self.bot.dispatch("选择画面")
            buttons = dict(self.bot.send.await_args.args[2])
            self.assertEqual(buttons["整个主屏幕 · 默认"], "全屏截图")
            self.assertEqual(len([k for k in buttons if k.startswith("Mac ·")]), 10)
            await self.bot.dispatch(buttons["下一页"])
            second = dict(self.bot.send.await_args.args[2])
            self.assertIn("上一页", second)
            token = second["Mac · App 10"].split()[1]
            self.assertEqual(json.loads(self.bot.get("shot:" + token))[2], dict(id=10))

    async def test_screen_upload(self):
        async def fake(folder, source):
            self.assertEqual(source, "main-display")
            (folder / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(16))
            return "ok"

        with (
            patch.object(pilot.review, "BASE", pilot.BASE),
            patch.object(pilot.review, "mac", side_effect=fake),
            patch.object(pilot.review, "upload", new_callable=AsyncMock) as upload,
        ):
            await self.bot.dispatch("截图")
            upload.assert_awaited_once()
            self.assertFalse(upload.await_args.args[1].exists())

    async def test_session_title_buttons(self):
        rows = {
            f"C{i}": (100 + i, pilot.TEST, f"项目记录 {i}", None) for i in range(23)
        }
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(
                pilot, "messages", return_value=[("我", str(i)) for i in range(8)]
            ),
        ):
            await self.bot.dispatch("搜索 项目记录")
            first = self.bot.send.await_args.args[2]
            self.assertEqual(len(first), 12)
            self.assertTrue(first[0][0].startswith("项目记录 0"))
            await self.bot.dispatch(dict(first)["下一页"])
            second = self.bot.send.await_args.args[2]
            self.assertEqual(len(second), 13)
            await self.bot.dispatch(second[0][1])
            self.assertFalse(self.bot.get("focus"))
            detail = dict(self.bot.send.await_args.args[2])
            await self.bot.dispatch(detail["更早消息"])
            older = dict(self.bot.send.await_args.args[2])
            self.assertIn("更新消息", older)
            await self.bot.dispatch(older["返回列表"])
            self.assertEqual(self.bot.send.await_args.args[0], "搜索结果 · 2/3")
            await self.bot.dispatch(detail["继续对话"])
            self.assertEqual(self.bot.get("focus"), "C10")
            await self.bot.dispatch("工作台")
            self.assertIn("当前 · Codex", self.bot.send.await_args.args[1])

    def test_left_aligned_options(self):
        from rendering import rich_card

        for title, label in [
            ("最近会话 · 1/2", "标题\nCodex · 无项目"),
            ("选择窗口截图 · 1/2", "Mac · 窗口"),
            ("工作台", "当前 Codex"),
            ("等你选择", "✓ 1 深色"),
        ]:
            data = rich_card(title, "内容", [(label, "x")])
            container = data["body"]["elements"][-1]["columns"][0]["elements"][0]
            self.assertEqual(container["tag"], "interactive_container")
            self.assertEqual(container["behaviors"][0]["value"]["pilot"], "x")
            self.assertTrue(
                all(el["text"]["text_align"] == "left" for el in container["elements"])
            )

    async def test_recent_engine_scope(self):
        rows = {
            f"{engine}{n}": (100 + n, pilot.TEST, "样例记录", None)
            for n in range(13)
            for engine in "AC"
        }
        with patch.object(pilot, "catalog", return_value=rows):
            for engine, other in [("C", "A"), ("A", "C")]:
                self.bot.select(engine + "1", pilot.TEST)
                for cmd in ("最近", "最近会话", "历史", "搜索 样例", "列表 10 样例"):
                    await self.bot.dispatch(cmd)
                    title, body, buttons = self.bot.send.await_args.args
                    self.assertIn(pilot.ENG[engine], body)
                    self.assertIn("13 个会话", body)
                    choices = [
                        action for _, action in buttons if action.startswith("查看 ")
                    ]
                    self.assertEqual(len(choices), 3 if cmd.startswith("列表") else 10)
                    self.assertTrue(
                        all(s.startswith("查看 " + engine) for s in choices)
                    )
                await self.bot.dispatch("打开工作台")
                labels = dict(self.bot.send.await_args.args[2])
                self.assertIn(
                    "当前 · " + pilot.ENG[engine], self.bot.send.await_args.args[1]
                )
                self.assertNotIn("切换到 " + pilot.ENG[other], labels)
                self.assertNotIn("Claude Code", str(labels))
            self.bot.select("C1", pilot.TEST)
            await self.bot.dispatch("查看 1")
            self.assertEqual(self.bot.send.await_args.args[0], "会话不可用")

    async def test_empty_scope_is_not_mixed(self):
        with patch.object(
            pilot, "catalog", return_value={"A9": (1, pilot.TEST, "test", None)}
        ):
            self.bot.select("Cnew", pilot.TEST)
            await self.bot.dispatch("最近")
            self.assertIn("没有匹配记录", self.bot.send.await_args.args[1])
            self.assertEqual(
                self.bot.send.await_args.args[2],
                [("按项目查看", "项目"), ("工作台", "工作台")],
            )

    @patch.object(pilot, "catalog", return_value={})
    async def test_dashboard_sections(self, _catalog):
        from rendering import rich_card

        self.bot.select("Ctest", pilot.TEST)
        for command in ["工作台", "状态", "切换到 Claude"]:
            await self.bot.dispatch(command)
            args, kwargs = self.bot.send.await_args
            title, body, buttons = args
            data = rich_card(
                title,
                body,
                buttons,
                markdown=False,
                groups=kwargs["groups"],
                footer=kwargs["footer"],
            )
            el = data["body"]["elements"]
            rows = [i for i, e in enumerate(el) if e["tag"] == "column_set"]
            self.assertEqual([len(el[i]["columns"]) for i in rows], [3, 3, 2, 2])
            self.assertEqual(
                [e["content"] for e in el if e["tag"] == "markdown"],
                ["**Codex**", "**Claude**", "**截图**", "**任务与测试**"],
            )
            for i in rows:
                self.assertEqual(el[i + 1]["tag"], "hr")
            controls = [col["elements"][0] for i in rows for col in el[i]["columns"]]
            self.assertEqual(
                [c["behaviors"][0]["value"]["pilot"] for c in controls],
                [cmd for _, cmd in buttons],
            )
            self.assertEqual(sum(c["disabled"] for c in controls), 0)

    async def test_board_project_pagination_preserves_section_and_focus(self):
        paths = [pilot.BASE / f"folder {i}" for i in range(11)]
        rows = {f"A{i}": (100 - i, paths[-1], "title", None) for i in range(11)}
        rows["C1"] = (80, paths[-1], "other", None)
        self.bot.select("C1", paths[-1], policy="项目可写")
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(pilot, "projects", return_value={p: p.name for p in paths}),
        ):

            async def click(label):
                await self.bot.dispatch(dict(self.bot.send.await_args.args[2])[label])

            await self.bot.dispatch("工作台")
            buttons = self.bot.send.await_args.args[2]
            await self.bot.dispatch(
                next(cmd for _, cmd in buttons if cmd == "浏览 A 项目")
            )
            await click("下一页")
            await self.bot.dispatch(self.bot.send.await_args.args[2][0][1])
            self.assertIn("Claude · 共 11 个会话", self.bot.send.await_args.args[1])
            await click("下一页")
            self.assertIn(
                "新建 Claude",
                dict(self.bot.send.await_args.args[2])["在项目中新建会话"],
            )
            await click("返回项目")
            self.assertIn("Claude", self.bot.send.await_args.args[1])
            self.assertEqual(self.bot.access("C1", paths[-1]), "项目可写")

    async def test_long_desktop_notice(self):
        self.bot.set_alerts(True)
        self.bot.select("C1", pilot.TEST)
        self.bot.put("latest:chat", "old")
        self.bot.send.return_value = "notice"
        with patch.object(
            pilot, "catalog", return_value={"A1": (1, pilot.TEST, "测试", None)}
        ):
            await self.bot.desktop_notice(
                "A1",
                "event",
                "已完成",
                (),
                "**开头**\npassword=secret123\n" + "很长" * 1800 + "结尾",
            )
        args, kw = self.bot.send.await_args
        self.assertIn("**开头**", args[1])
        self.assertNotIn("secret123", args[1])
        self.assertTrue(kw["rich"])
        pages = [args[1]]
        while "下一页" in dict(args[2]):
            self.assertLess(len(pages), 5)
            await self.bot.dispatch(dict(args[2])["下一页"], origin="notice")
            args, kw = self.bot.send.await_args
            pages.append(args[1])
        self.assertEqual(sum(page.count("很长") for page in pages), 1800)
        self.assertIn("结尾", args[1])
        self.assertEqual(kw["update"], "notice")
        self.assertFalse(kw["target"])
        self.assertIn("通知进入 A1", dict(args[2]).values())
        self.assertEqual(self.bot.get("focus"), "C1")
        self.assertEqual(self.bot.get("latest:chat"), "old")

    async def test_create_project_from_each_agent_list(self):
        for code, label in pilot.ENG.items():
            self.bot.select("Cprevious", pilot.TEST, policy="项目可写")
            self.bot.send.return_value = "input" + code
            await self.bot.dispatch(f"浏览 {code} 项目")
            action = dict(self.bot.send.await_args.args[2])["新建项目"]
            await self.bot.dispatch(action, origin="list")
            self.assertIn(label, self.bot.send.await_args.args[0])
            reply = {
                **self.event,
                "reply_to": "input" + code,
                "message_id": "name" + code,
                "content": "旅行助手 v1.0",
            }
            await self.bot.event(reply)
            root = pilot.HOME / "Workspace" / "MacPilot" / label / "旅行助手 v1.0"
            self.assertTrue(root.is_dir())
            self.assertIn(root, pilot.projects(code))
            self.assertNotIn(root, pilot.projects("C" if code == "A" else "A"))
            self.assertEqual(self.bot.access("Cprevious", pilot.TEST), "项目可写")
            buttons = dict(self.bot.send.await_args.args[2])
            await self.bot.event(
                {**reply, "message_id": "again" + code, "content": "另一个"}
            )
            self.assertFalse((root.parent / "另一个").exists())
            with patch.object(pilot, "open_project") as launch:
                await self.bot.dispatch(buttons["在桌面端打开项目"], origin="created")
                launch.assert_awaited_once_with(code, root)
            await self.bot.dispatch(buttons["在项目中新建会话"])
            key = self.bot.get("focus")
            self.assertTrue(key.startswith(code + "new"))
            self.assertEqual(self.bot.get("dir:" + key), str(root))
            self.assertFalse(self.bot.access(key, root))
            with patch.object(
                pilot.sidebar,
                "codex" if code == "C" else "claude",
                return_value={pilot.TEST: "Other", root: "Custom"},
            ):
                self.assertEqual(
                    list(pilot.projects(code).items()),
                    [(pilot.TEST, "Other"), (root, "Custom")],
                )

    def test_create_project_rejects_paths_collisions_and_links(self):
        for name in ("", "..", "/tmp", "../x", "a/b", ".git", "a\nb", "a" * 65):
            with self.assertRaises(ValueError):
                pilot.create_project("C", name)
        root = pilot.create_project("C", "Example")
        (root / "keep").touch()
        with self.assertRaises(FileExistsError):
            pilot.create_project("C", "Example")
        self.assertTrue((root / "keep").exists())
        pilot.project_root("A").symlink_to(pilot.TEST, target_is_directory=True)
        with self.assertRaises(OSError):
            pilot.create_project("A", "Outside")
        self.assertFalse((pilot.TEST / "Outside").exists())
        self.assertFalse(pilot.projects("A"))

    async def test_desktop_project_launch_arguments(self):
        import engines

        with patch.object(engines, "launch_desktop", return_value=0) as launch:
            await engines.open_project("A", pilot.TEST)
            launch.assert_awaited_once_with(pilot.TEST, "claude", "--desktop")
            await engines.open_project("C", pilot.TEST)
            launch.assert_awaited_with(
                pilot.TEST, "/usr/bin/open", "-b", "com.openai.codex", str(pilot.TEST)
            )

    async def test_project_tree(self):
        paths = [pilot.ROOT / f"Example {i:02}" for i in range(12)]
        rows = {f"C{i}": (100 - i, paths[10], "Sample", None) for i in range(11)}
        rows["A1"] = (200, paths[10], "Claude only", None)
        rows["C12"] = (90, paths[0], "Example 10", None)
        with (
            patch.object(
                pilot,
                "projects",
                return_value={p: p.name for p in [paths[10], *paths[:10], paths[11]]},
            ),
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(pilot, "HOME", pilot.BASE),
        ):
            self.bot.select("Cnew", paths[0])
            await self.bot.dispatch("项目")
            create_button, *buttons = self.bot.send.await_args.args[2]
            self.assertEqual(create_button, ("新建项目", "创建项目 C"))
            self.assertEqual(
                len([c for _, c in buttons if c.startswith("项目会话 ")]), 10
            )
            self.assertEqual(buttons[0][0], "▸ Example 10 · 11 个会话")
            await self.bot.dispatch(dict(buttons)["下一页"])
            second = self.bot.send.await_args.args[2]
            self.assertEqual(len(second), 4)
            await self.bot.dispatch(second[0][1])
            self.assertIn("共 0 个会话", self.bot.send.await_args.args[1])
            await self.bot.dispatch(dict(self.bot.send.await_args.args[2])["返回项目"])
            self.assertEqual(self.bot.send.await_args.args[2], second)
            await self.bot.dispatch(buttons[0][1])
            self.assertIn("共 11 个会话", self.bot.send.await_args.args[1])
            await self.bot.dispatch(dict(self.bot.send.await_args.args[2])["下一页"])
            self.assertEqual(
                [
                    cmd.split()[1]
                    for _, cmd in self.bot.send.await_args.args[2]
                    if cmd.startswith("查看 ")
                ],
                ["C10"],
            )
            self.assertEqual(self.bot.get("focus"), "Cnew")

    async def test_remember_agent_without_restoring_expired_focus(self):
        rows = {k: (100, pilot.TEST, k, None) for k in ("C1", "A1")}
        with patch.object(pilot, "catalog", return_value=rows):
            await self.bot.dispatch("新建 Codex test")
            await self.bot.dispatch("切换到 Claude")
            self.bot.db.execute("delete from routes")
            bot = pilot.Pilot()
            self.addCleanup(bot.db.close)
            bot.send = AsyncMock()
            await bot.dispatch("工作台", origin="old")
            _, body, buttons = bot.send.await_args.args
            self.assertIn("上次使用 · Claude", body)
            self.assertIn("进入会话 A1", dict(buttons).values())
            self.assertIn("进入会话 C1", dict(buttons).values())
            self.assertFalse(bot.get("focus"))
            await bot.dispatch("项目")
            self.assertIn("Claude", bot.send.await_args.args[1])
            await bot.dispatch("新建会话")
            self.assertTrue(bot.get("focus").startswith("Anew"))
            await bot.dispatch("切换到 Codex")
            await bot.dispatch("退出")
            await bot.dispatch("工作台")
            self.assertIn("上次使用 · Codex", bot.send.await_args.args[1])
            self.assertFalse(bot.get("focus"))

    async def test_migrate_old_expired_agent(self):
        self.bot.put("focus", "C123", -1)
        bot = pilot.Pilot()
        self.addCleanup(bot.db.close)
        bot.send = AsyncMock()
        with patch.object(pilot, "catalog", return_value={}):
            await bot.dispatch("/")
        self.assertIn("上次使用 · Codex", bot.send.await_args.args[1])
        self.assertFalse(bot.get("focus"))

    async def test_board_recent_direct_entry(self):
        rows = {
            f"{agent}{i}": (100 - i, pilot.TEST, f"✓ 标题 {i}", None)
            for i in range(7)
            for agent in "CA"
        }
        self.bot.select("Cnew", pilot.TEST)
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(
                pilot, "messages", return_value=[("我", str(i)) for i in range(7)]
            ),
        ):
            for cmd, agent in [("工作台", "C"), ("切换到 Claude", "A")]:
                await self.bot.dispatch(cmd)
                (title, body, buttons), kw = self.bot.send.await_args
                self.assertTrue(self.bot.get("focus").startswith(agent))
                data = pilot.rendering.rich_card(
                    title, body, buttons, groups=kw["groups"]
                )
                elements = data["body"]["elements"]
                self.assertNotIn("Agent 切换", str(elements))
                for idx, code in enumerate("CA"):
                    block = buttons[idx * 6 : idx * 6 + 6]
                    self.assertEqual(
                        [c for _, c in block[:3]],
                        [f"进入会话 {code}{i}" for i in range(3)],
                    )
                    self.assertEqual(
                        block[3:],
                        [
                            (
                                "新建会话（项目无关）",
                                f"新建 {pilot.ENG[code]} --standalone",
                            ),
                            ("查看项目列表", f"浏览 {code} 项目"),
                            ("刷新", "状态"),
                        ],
                    )
                    heading = next(
                        n
                        for n, e in enumerate(elements)
                        if e.get("content") == f"**{pilot.ENG[code]}**"
                    )
                    for el in elements[heading + 1 : heading + 4]:
                        btn = el["columns"][0]["elements"][0]
                        self.assertEqual(btn["border_color"], "grey")
                        self.assertIn("无项目 ·", btn["elements"][1]["text"]["content"])
                    self.assertEqual(
                        [c["weight"] for c in elements[heading + 4]["columns"]],
                        [5, 3, 2],
                    )
                    self.assertEqual(elements[heading + 5]["tag"], "hr")
            await self.bot.dispatch(buttons[7][1])
            self.assertEqual(self.bot.get("focus"), "A1")
            self.assertIn("已进入会话", self.bot.send.await_args.args[1])
            await self.bot.dispatch(dict(self.bot.send.await_args.args[2])["更早消息"])
            self.assertIn(("返回工作台", "工作台"), self.bot.send.await_args.args[2])
            await self.bot.dispatch("状态")
            labels = {cmd: label for label, cmd in self.bot.send.await_args.args[2]}
            self.assertIn("当前会话 · 无项目", labels["进入会话 A1"])
            self.assertEqual(labels["通知进入 A1"], "接管当前会话（可写）")

    async def test_sidebar_exact_routes_and_removal(self):
        first = pilot.BASE / "deep" / "folder" / "same"
        second = pilot.BASE / "other" / "same"
        paths = {first: "same", second: "same"}
        self.bot.select("Cnew", pilot.TEST)
        with (
            patch.object(pilot.sidebar, "codex", return_value=paths),
            patch.object(pilot.sidebar, "claude", return_value={}),
            patch.object(pilot, "catalog", return_value={}),
        ):
            await self.bot.dispatch("项目")
            create_button, *buttons = self.bot.send.await_args.args[2]
            self.assertEqual(create_button, ("新建项目", "创建项目 C"))
            self.assertNotEqual(buttons[0][0], buttons[1][0])
            self.assertIsNone(pilot.resolve_project("same", "C"))
            await self.bot.dispatch(buttons[0][1])
            create = dict(self.bot.send.await_args.args[2])["在项目中新建会话"]
            await self.bot.dispatch(create)
            self.assertEqual(self.bot.get("dir:" + self.bot.get("focus")), str(first))
            del paths[first]
            await self.bot.dispatch(create)
            self.assertEqual(self.bot.send.await_args.args[0], "未找到项目")
            await self.bot.dispatch(buttons[0][1])
            self.assertEqual(self.bot.send.await_args.args[0], "项目不可用")

    def test_codex_live_order(self):
        import json
        import sqlite3

        home = pilot.BASE.resolve()
        (home / ".codex").mkdir()
        dirs = [home / "one" / "two" / "three", home / "sibling"]
        for p in dirs:
            p.mkdir(parents=True)
        db = sqlite3.connect(home / ".codex/.codex-global-state.sqlite")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE settings(key,value)")
        db.execute(
            "INSERT INTO settings VALUES('local-projects',?)",
            (json.dumps({p.name: {"rootPaths": [str(p)]} for p in dirs}),),
        )
        db.execute(
            "INSERT INTO settings VALUES('unified-sidebar-project-order-v1',?)",
            (json.dumps(["codex:project:sibling", "codex:project:three"]),),
        )
        db.commit()
        self.assertEqual(list(pilot.sidebar.codex(home)), dirs[::-1])
        db.execute("DELETE FROM settings WHERE key LIKE 'unified%'")
        db.commit()
        self.assertEqual(list(pilot.sidebar.codex(home)), dirs)

    def test_claude_order_alias_and_archive(self):
        import json

        home = pilot.BASE.resolve()
        base = home / "Library/Application Support/Claude"
        account = "a" * 36
        sessions = base / "claude-code-sessions" / account / "org"
        sessions.mkdir(parents=True)
        (base / "config.json").write_text(
            json.dumps({"bootSideSessions": {"accountUuid": account}})
        )
        folders = [home / "a" / "nested" / name for name in ("repo", "newer", "old")]
        for i, p in enumerate(folders):
            p.mkdir(parents=True)
            (sessions / f"local_{i}.json").write_text(
                json.dumps(dict(originCwd=str(p), lastActivityAt=i, isArchived=i == 2))
            )
        (folders[0] / ".git").mkdir()
        (folders[0] / ".git/config").write_text(
            '[remote "origin"]\n url = git@github.com:org/alias.git\n'
        )
        with patch.object(
            pilot.sidebar.subprocess,
            "check_output",
            return_value=json.dumps(["org/alias", str(folders[1])]),
        ):
            self.assertEqual(
                list(pilot.sidebar.claude(home).items()),
                [(folders[0], "alias"), (folders[1], "newer")],
            )

    async def test_codex_busy_recovery(self):
        import engines

        async def responses(proc):
            yield {"id": 1, "result": {}}
            yield {
                "id": 2,
                "error": {
                    "code": -32600,
                    "message": "thread abc already has an active writer",
                },
            }

        with (
            patch.object(engines, "receive", responses),
            patch.object(engines, "put", new_callable=AsyncMock) as sender,
            patch.object(
                engines,
                "desktop_turn",
                new_callable=AsyncMock,
                return_value=("orig", "ok"),
            ) as desktop,
        ):
            job = {}
            self.assertEqual(
                await engines.codex(None, "orig", pilot.TEST, "msg", False, job),
                ("orig", "ok"),
            )
            desktop.assert_awaited_once_with(None, "orig", pilot.TEST, "msg", job)
            self.assertEqual(
                [c.args[1]["method"] for c in sender.await_args_list],
                ["initialize", "initialized", "thread/resume"],
            )

    async def test_desktop_identity(self):
        import io
        import json

        import engines

        rows = [
            dict(
                type="item_completed",
                turn_id="other",
                item=dict(type="UserMessage", client_id="someone"),
            ),
            dict(type="task_complete", turn_id="other", last_agent_message="wrong"),
            dict(
                type="item_completed",
                turn_id="ok",
                item=dict(type="UserMessage", client_id="mine"),
            ),
            dict(type="task_complete", turn_id="other", last_agent_message="wrong"),
            *[
                dict(
                    type="item_completed",
                    turn_id=turn,
                    item=dict(
                        type="AgentMessage",
                        phase="commentary",
                        content=[dict(type="Text", text=turn)],
                    ),
                )
                for turn in ("other", "ok")
            ],
            dict(type="task_complete", turn_id="ok", last_agent_message="right"),
        ]
        stream = io.BytesIO(
            b"".join(
                json.dumps(dict(type="event_msg", payload=p)).encode() + b"\n"
                for p in rows
            )
        )
        notes = []
        self.assertEqual(
            await engines.desktop_result(
                stream, "orig", "mine", {"progress": notes.append}
            ),
            ("orig", "right"),
        )
        self.assertEqual(notes, ["ok"])

    async def test_desktop_cancel_and_confirmation(self):
        import asyncio

        import engines

        log = pilot.BASE / "test.jsonl"
        log.touch()
        job = {"ask": AsyncMock(return_value=["取消"])}
        with (
            patch.object(engines, "desktop_history", return_value=(log, "完整访问")),
            patch.object(engines, "queue_rpc", new_callable=AsyncMock) as queue,
        ):
            with self.assertRaises(engines.EngineError):
                await engines.desktop_turn(None, "orig", pilot.TEST, "test", job)
            queue.assert_not_called()
            job["ask"].return_value = ["确认在原会话执行"]
            queue.side_effect = [{"queuedSubmission": {"id": "q1"}}, {"deleted": True}]
            with patch.object(
                engines, "desktop_result", side_effect=asyncio.CancelledError
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await engines.desktop_turn(None, "orig", pilot.TEST, "test", job)
            self.assertTrue(job["withdrawn"])
            self.assertEqual(queue.await_args_list[0].kwargs["threadId"], "orig")
            queue.assert_awaited_with(
                None, 5, "thread/queue/delete", threadId="orig", queuedSubmissionId="q1"
            )

    async def test_session_buttons_keep_agent_and_project(self):
        root = pilot.BASE / "a" / "project name"
        root.mkdir(parents=True)
        rows = {"A1": (100, root, "title", None)}
        with (
            patch.object(pilot, "catalog", return_value=rows),
            patch.object(pilot, "messages", return_value=[]),
            patch.object(pilot.sidebar, "claude", return_value={root: root.name}),
        ):
            for cmd in [
                "查看 A1",
                "继续 A1",
                "进入会话 A1",
                "项目会话 0 0 " + str(root),
            ]:
                self.bot.select("A1", root)
                await self.bot.dispatch(cmd)
                action = dict(self.bot.send.await_args.args[2])["在项目中新建会话"]
                self.bot.select("Cnew", pilot.TEST)
                await self.bot.dispatch(action)
                key = self.bot.get("focus")
                self.assertTrue(key.startswith("Anew"))
                self.assertEqual(self.bot.get("dir:" + key), str(root))
                self.assertEqual(self.bot.get("dir:A1"), str(root))

    async def test_standalone_chat(self):
        with (
            patch.object(
                pilot, "catalog", return_value={"C1": (100, pilot.TEST, "title", None)}
            ),
            patch.object(pilot, "messages", return_value=[]),
        ):
            await self.bot.dispatch("进入会话 C1")
            seen = set()
            for _ in range(2):
                buttons = dict(self.bot.send.await_args.args[2])
                self.assertNotIn("在项目中新建会话", buttons)
                await self.bot.dispatch(buttons["新建会话（项目无关）"])
                key = self.bot.get("focus")
                root = Path(self.bot.get("dir:" + key))
                self.assertEqual(root.parent, pilot.BASE / "chats")
                self.assertIn(root, pilot.projects())
                self.assertNotIn(root, pilot.projects("C"))
                self.assertNotIn(root, seen)
                seen.add(root)

    async def test_board_wording(self):
        await self.bot.dispatch("工作台")
        buttons = dict(self.bot.send.await_args.args[2])
        self.assertEqual(
            [
                cmd
                for name, cmd in self.bot.send.await_args.args[2]
                if name == "查看项目列表"
            ],
            ["浏览 C 项目", "浏览 A 项目"],
        )
        self.assertEqual(buttons["选择窗口截图"], "选择画面")

    async def test_progress_edits_then_one_final_message(self):
        import asyncio
        import json

        patched = asyncio.Event()
        edits = []
        sent = []

        async def api(*args, body):
            if args[1] == "+messages-send":
                self.assertEqual(len(edits), 2)
                sent.append(json.loads(body))
                return {"data": {"message_id": "result"}}
            self.assertEqual(args[:3], ("im", "messages", "patch"))
            self.assertEqual(args[args.index("--message-id") + 1], "mid")
            edits.append(json.loads(json.loads(body)["content"]))
            if len(edits) == 1:
                patched.set()
                await asyncio.sleep(0.04)
            return {}

        async def run(*args):
            emit = args[-1]["progress"]
            for t in ["first", "second", "third", "password=hidden", "password=hidden"]:
                emit(t)
            await asyncio.wait_for(patched.wait(), 2)
            return "Cdone", "final"

        self.bot.send = pilot.Pilot.send.__get__(self.bot)
        with (
            patch.object(pilot, "cli", side_effect=api),
            patch.object(pilot, "run", side_effect=run),
            patch.object(pilot, "PROGRESS_INTERVAL", 0),
        ):
            self.bot.start_job(
                "Cnew", "C", "", pilot.TEST, "hello", False, "Codex", "job", "mid"
            )
            await self.bot.jobs["Cnew"]["task"]
        self.assertEqual(len(edits), 2)
        text = edits[0]["body"]["elements"][0]["text"]["content"]
        self.assertNotIn("first", text)
        self.assertIn("second", text)
        self.assertNotIn("password", text)
        self.assertEqual(text.count("已隐藏"), 1)
        self.assertIn("已完成", edits[1]["body"]["elements"][0]["text"]["content"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["body"]["elements"][0]["content"], "final")
        self.assertEqual(self.bot.get("result"), "Cdone")
        self.assertEqual(self.bot.get("mid"), "Cdone")
        self.assertFalse(
            self.bot.db.execute(
                "SELECT 1 FROM routes WHERE value='停止 job'"
            ).fetchone()
        )

    async def test_failed_progress_never_sends(self):
        self.bot.send = pilot.Pilot.send.__get__(self.bot)
        with patch.object(pilot, "cli", side_effect=RuntimeError()) as call:
            await self.bot.progress_card(
                dict(label="C", id="job", mid="m", start=time.time(), stage="执行中"),
                ["working"],
            )
            call.assert_awaited_once()
            self.assertEqual(call.await_args.args[2], "patch")

    async def test_inline_results(self):
        self.bot.send.return_value = "m"
        await self.bot.show_result("", "Claude", ["one", "two"], "A1")
        self.assertFalse(self.bot.send.await_args.kwargs["update"])
        await self.bot.dispatch("结果页 1", origin="m")
        args, kw = self.bot.send.await_args
        self.assertEqual(args[1], "two")
        self.assertEqual(
            args[2],
            [
                ("上一页", "结果页 0"),
                ("接管此会话（可写）", "通知进入 A1"),
                ("只追问", "旁问 A1"),
                pilot.HOME_BUTTON,
            ],
        )
        self.assertEqual(kw["update"], "m")
        self.assertTrue(kw["edit_only"])

    async def test_progress_sources(self):
        import engines

        notes = []
        job = {"progress": notes.append}

        async def codex_events(proc):
            for phase in ("commentary", "final_answer"):
                yield dict(
                    method="item/completed",
                    params=dict(
                        item=dict(type="agentMessage", phase=phase, text=phase)
                    ),
                )
            yield dict(
                method="turn/completed", params=dict(turn=dict(status="completed"))
            )

        async def claude_events(proc):
            yield dict(
                type="assistant",
                message=dict(
                    content=[
                        dict(type=t, text=t) for t in ("thinking", "text", "tool_use")
                    ]
                ),
            )
            yield dict(type="result", session_id="a", result="done")

        with patch.object(engines, "put", new_callable=AsyncMock):
            with patch.object(engines, "receive", codex_events):
                self.assertEqual(
                    await engines.codex(None, "c", pilot.TEST, "", False, job),
                    ("c", "final_answer"),
                )
            with patch.object(engines, "receive", claude_events):
                self.assertEqual(
                    await engines.claude(None, "a", pilot.TEST, "", False, job),
                    ("a", "done"),
                )
        self.assertEqual(notes, ["commentary", "text"])

    async def test_restore_original_turn_without_replay(self):
        import json

        log = pilot.BASE / "history.jsonl"
        rows = [
            dict(
                type="item_completed",
                turn_id="t",
                item=dict(type="UserMessage", client_id="x"),
            ),
            dict(
                type="item_completed",
                turn_id="t",
                item=dict(
                    type="AgentMessage",
                    phase="final_answer",
                    content=[dict(type="Text", text="complete")],
                ),
            ),
            dict(type="task_complete", turn_id="t"),
        ]
        log.write_text(
            "".join(json.dumps(dict(type="event_msg", payload=r)) + "\n" for r in rows)
        )
        self.bot.put("m", "C1")
        self.bot.put(
            "progress:C1",
            json.dumps(
                dict(
                    mid="m",
                    id="job",
                    cwd=str(pilot.TEST),
                    start=time.time(),
                    offset=0,
                    client_id="x",
                )
            ),
        )
        with (
            patch.object(
                pilot, "catalog", return_value={"C1": (100, pilot.TEST, "title", log)}
            ),
            patch.object(pilot, "run") as run,
        ):
            await self.bot.restore_progress()
            await self.bot.jobs["C1"]["task"]
            run.assert_not_called()
        self.assertEqual(self.bot.send.await_args.args[1], "complete")
        self.assertEqual(self.bot.send.await_args.kwargs["update"], "")
        self.assertFalse(self.bot.get("progress:C1"))

    async def test_result_home_survives_route_expiry(self):
        import json

        self.bot.send = pilot.Pilot.send.__get__(self.bot)
        with patch.object(pilot, "cli", return_value={}) as api:
            await self.bot.show_result("m", "Codex", ["done"], "C1")
            card = json.loads(json.loads(api.await_args.kwargs["body"])["content"])
            button = card["body"]["elements"][-1]["columns"][-1]["elements"][0]
            self.assertEqual(button["elements"][0]["text"]["content"], "回到工作台")
            value = button["behaviors"][0]["value"]
        self.bot.send = AsyncMock()
        self.bot.select("C1", pilot.TEST)
        self.assertFalse(self.bot.get("m:" + value["pilot"]))
        event = dict(
            type="card.action.trigger",
            chat_id="chat",
            operator_id="owner",
            timestamp=int(time.time() * 1000),
            message_id="m",
            event_id="return",
            action_value=value,
        )
        await self.bot.event({**event, "operator_id": "other"})
        await self.bot.event({**event, "chat_id": "other"})
        self.bot.send.assert_not_called()
        await self.bot.event(event)
        await self.bot.event(event)
        self.bot.send.assert_awaited_once()
        self.assertIn("Mac Pilot", self.bot.send.await_args.args[0])
        self.assertFalse(self.bot.send.await_args.kwargs["update"])
        self.assertEqual(self.bot.get("focus"), "C1")
        await self.bot.event({**self.event, "content": "/"})
        self.assertIn("Mac Pilot", self.bot.send.await_args.args[0])
        self.assertEqual(self.bot.send.await_count, 2)

    async def test_shortcuts(self):
        for text, expected in [
            ("／HELP", "快捷指令"),
            ("/?", "快捷指令"),
            ("/search Foo Bar", "搜索 Foo Bar"),
            ("/pending", "等待我回答"),
            ("/Users/example", "/Users/example"),
            ("/screen later", "/screen later"),
        ]:
            self.assertEqual(pilot.shortcut(text), expected)
        for i, (cmd, title) in enumerate(
            [
                ("/help", "快捷指令"),
                ("/pending", "等待我回答"),
                ("/last", "最近结果"),
                ("/claude", "Mac Pilot"),
                ("/recent", "最近会话"),
                ("/projects", "选择项目"),
            ]
        ):
            await self.bot.event({**self.event, "message_id": str(i), "content": cmd})
            self.assertIn(title, self.bot.send.await_args.args[0])
        self.assertTrue(self.bot.get("focus").startswith("Anew"))

    async def test_question_and_progress_share_card_before_final(self):
        import asyncio

        async def run(*args):
            job = args[-1]
            job["progress"]("progress")
            await job["ask"](dict(question="Pick", options=[dict(label="yes")]))
            return "Cdone", "final answer"

        self.bot.send.side_effect = lambda *args, **kw: kw.get("update") or "fresh"
        with (
            patch.object(pilot, "run", side_effect=run) as engine,
            patch.object(pilot, "PROGRESS_INTERVAL", 0),
        ):
            self.bot.start_job(
                "Cnew", "C", "", pilot.TEST, "test", False, "Codex", "job", "m"
            )
            task = self.bot.jobs["Cnew"]["task"]
            await asyncio.sleep(1.1)
            self.assertEqual(self.bot.send.await_count, 1)
            self.assertIn("等你选择", self.bot.send.await_args.args[0])
            code = self.bot.get("question:m")
            await self.bot.decisions.route("决策 " + code + " 1", "", "m")
            await asyncio.wait_for(task, 2)
            self.assertFalse(self.bot.get("question:m"))
            self.assertTrue(
                all(
                    c.kwargs["update"] == "m"
                    for c in self.bot.send.await_args_list[:-1]
                )
            )
            self.assertEqual(self.bot.send.await_args.kwargs["update"], "")
            self.assertEqual(self.bot.send.await_args.args[1], "final answer")
            self.bot.select("Anew", pilot.TEST)
            await self.bot.event({**self.event, "content": "／LAST"})
            self.assertEqual(self.bot.send.await_args.args[1], "final answer")
            self.assertEqual(self.bot.send.await_args.kwargs["target"], "Cdone")
            self.assertEqual(self.bot.send.await_args.kwargs["update"], "")
            self.assertEqual(self.bot.get("focus"), "Anew")
            engine.assert_awaited_once()

    async def test_shortcut_as_answer(self):
        import asyncio

        self.bot.send.return_value = "q"
        job = dict(start=time.time(), stage="run", label="C", id="job")
        task = asyncio.create_task(
            self.bot.decisions.ask(job, dict(question="command?"))
        )
        await asyncio.sleep(0)
        await self.bot.event({**self.event, "reply_to": "q", "content": "/stop"})
        self.assertEqual(await asyncio.wait_for(task, 1), ["/stop"])

    async def test_progress_patch_failure_does_not_block_result(self):
        self.bot.send = pilot.Pilot.send.__get__(self.bot)
        with (
            patch.object(
                pilot,
                "cli",
                side_effect=[RuntimeError(), {"data": {"message_id": "new"}}],
            ) as api,
            patch.object(pilot, "run", return_value=("C1", "answer")),
        ):
            self.bot.start_job(
                "C1", "C", "1", pilot.TEST, "prompt", False, "Codex", "job", "old"
            )
            await self.bot.jobs["C1"]["task"]
        self.assertEqual(
            [c.args[1] for c in api.await_args_list], ["messages", "+messages-send"]
        )
        self.assertEqual(self.bot.get("new"), "C1")

    async def test_failed_delivery_falls_back_to_progress_card(self):
        import json

        self.bot.send = pilot.Pilot.send.__get__(self.bot)
        with (
            patch.object(
                pilot,
                "cli",
                side_effect=[{}, TimeoutError(), RuntimeError(), RuntimeError(), {}],
            ) as api,
            patch.object(pilot, "run", side_effect=TimeoutError()),
        ):
            self.bot.start_job(
                "C1", "C", "1", pilot.TEST, "prompt", False, "Codex", "job", "old"
            )
            await self.bot.jobs["C1"]["task"]
        calls = api.await_args_list
        self.assertEqual(len(calls), 5)
        self.assertEqual(
            len({c.args[c.args.index("--idempotency-key") + 1] for c in calls[1:-1]}), 1
        )
        self.assertIn("old", calls[-1].args)
        self.assertIn("已超时", json.loads(calls[-1].kwargs["body"])["content"])
        self.assertIn("已超时", self.bot.get("latest:chat"))

    async def test_standalone_entry_points(self):
        root = pilot.BASE / "project"
        root.mkdir()
        seen = set()
        for agent in ("C", "A"):
            for menu in ("工作台", "快捷指令"):
                previous = agent + "existing"
                self.bot.select(previous, root)
                await self.bot.dispatch(menu)
                actions = [
                    cmd
                    for name, cmd in self.bot.send.await_args.args[2]
                    if name == "新建会话（项目无关）"
                ]
                if menu == "工作台":
                    action = actions["CA".index(agent)]
                    self.bot.select(("C" if agent == "A" else "A") + "other", root)
                else:
                    action = actions[0]
                    self.assertEqual(action, pilot.shortcut("/new"))
                await self.bot.dispatch(action)
                key = self.bot.get("focus")
                self.assertTrue(key.startswith(agent + "new"))
                path = Path(self.bot.get("dir:" + key))
                self.assertEqual(path.parent, pilot.BASE / "chats")
                self.assertNotIn(path, seen)
                self.assertEqual(list(path.iterdir()), [])
                self.assertEqual(self.bot.get("dir:" + previous), str(root))
                self.assertNotIn(path, pilot.projects(agent))
                seen.add(path)

    async def test_standalone_entry_without_agent(self):
        await self.bot.dispatch("快捷指令")
        await self.bot.dispatch(
            dict(self.bot.send.await_args.args[2])["新建会话（项目无关）"]
        )
        self.assertFalse(self.bot.get("focus"))
        choices = dict(self.bot.send.await_args.args[2])
        self.assertEqual(set(choices), {"Codex", "Claude"})
        await self.bot.dispatch(choices["Claude"])
        key = self.bot.get("focus")
        self.assertTrue(key.startswith("Anew"))
        self.assertEqual(Path(self.bot.get("dir:" + key)).parent, pilot.BASE / "chats")
