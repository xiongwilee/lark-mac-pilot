import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import codex_permission
import desktop_alerts


class DesktopEvents(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.path = self.home / "log"
        self.path.touch()
        self.sid = str(uuid4())
        self.turn = str(uuid4())
        self.watcher = desktop_alerts.DesktopAlerts(self.home)
        self.files = {"C" + self.sid: self.path}
        self.enterContext(
            patch.object(desktop_alerts, "sources", return_value=self.files)
        )
        self.assertEqual(self.watcher.poll(), [])

    def append(self, event, **kw):
        row = dict(timestamp=datetime.now(timezone.utc).isoformat(), type=event, **kw)
        with self.path.open("a") as f:
            f.write(json.dumps(row) + "\n")

    def test_codex_events(self):
        self.append(
            "event_msg",
            payload=dict(
                type="item_completed",
                turn_id=self.turn,
                item=dict(type="UserMessage", client_id="mine"),
            ),
        )
        self.append(
            "response_item",
            payload=dict(
                type="function_call", call_id="q", name="request_user_input_async"
            ),
        )
        self.append("event_msg", payload=dict(type="task_complete", turn_id=self.turn))
        events = self.watcher.poll()
        self.assertEqual([e[2] for e in events], ["需要确认", "已完成"])
        self.assertTrue(all("mine" in e[3] for e in events))
        self.assertEqual(self.watcher.poll(), [])

    def test_claude_waiting_and_finish(self):
        key = "A" + self.sid
        self.files.clear()
        self.files[key] = self.path
        folder = self.home / ".claude/sessions"
        folder.mkdir(parents=True)
        flag = folder / f"{os.getpid()}.json"
        flag.write_text(
            json.dumps(
                dict(
                    entrypoint="claude-desktop",
                    sessionId=self.sid,
                    status="waiting",
                    statusUpdatedAt=123,
                )
            )
        )
        self.assertEqual(self.watcher.poll(), [(key, "123", "需要确认", (), "")])
        self.assertFalse(self.watcher.poll())
        flag.unlink()
        for source in ("sdk-cli", "claude-desktop"):
            self.append(
                "assistant",
                entrypoint=source,
                sessionId=self.sid,
                message=dict(
                    id="m",
                    stop_reason="end_turn",
                    content=[
                        dict(type="thinking", thinking="private"),
                        dict(type="text", text="正文"),
                    ],
                ),
            )
        self.assertEqual(self.watcher.poll(), [(key, "m", "已完成", (), "正文")])

    def test_codex_body_and_question(self):
        self.append(
            "response_item",
            payload=dict(
                type="function_call",
                name="request_user_input",
                call_id="q",
                arguments=json.dumps(
                    {
                        "questions": [
                            {"question": "请选择", "options": [{"label": "选项一"}]},
                            {"isSecret": True, "question": "hidden"},
                        ]
                    }
                ),
            ),
        )
        self.append(
            "event_msg",
            payload=dict(
                type="task_complete",
                turn_id=self.turn,
                last_agent_message="**最终回复**",
            ),
        )
        question, done = self.watcher.poll()
        self.assertEqual(question[4], "请选择\n- 选项一")
        self.assertEqual(done[4], "**最终回复**")

    def test_permission_no_payload(self):
        folder = self.home / ".mac-pilot/permissions"
        codex_permission.record(
            dict(
                hook_event_name="PermissionRequest",
                session_id=self.sid,
                turn_id=self.turn,
                tool_input={"command": "secret"},
            ),
            folder,
        )
        self.assertEqual(next(folder.iterdir()).read_bytes(), b"")
        self.assertEqual(self.watcher.poll()[0][2], "需要授权")
        self.assertFalse(self.watcher.poll())

    def test_partial_lines_and_no_replay(self):
        self.append("event_msg", payload=dict(type="task_complete", turn_id=self.turn))
        self.assertFalse(desktop_alerts.DesktopAlerts(self.home).poll())
        with self.path.open("a") as f:
            f.write('{"type":"event_msg",')
            f.flush()
            self.assertEqual(len(self.watcher.poll()), 1)
            f.write(
                '"timestamp":"2099-01-01T00:00:00Z","payload":{"type":"task_complete","turn_id":"next"}}\n'
            )
        self.assertEqual(self.watcher.poll()[0][1], "next")
