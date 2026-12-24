"""Codex PermissionRequest observer. No stdout, decision, command or tool payload."""

import json
import os
import sys
import tempfile
from pathlib import Path
from uuid import UUID


def record(data, folder):
    if data.get("hook_event_name") != "PermissionRequest":
        return
    sid = UUID(data["session_id"])
    turn = UUID(data["turn_id"])
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, _ = tempfile.mkstemp(prefix=f"{sid}.{turn}.", dir=folder)
    os.close(fd)


if __name__ == "__main__":
    try:
        record(json.load(sys.stdin), Path.home() / ".mac-pilot/permissions")
    except (ValueError, TypeError, KeyError, OSError, AttributeError):
        pass
