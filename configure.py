"""Local setup only. Does not send messages or subscribe to a chat."""

import json
import re
import subprocess

from pilot import BASE, TEST


def configure():
    status = json.loads(
        subprocess.check_output(["lark-cli", "auth", "status", "--json"])
    )
    app = status.get("appId", "")
    if not re.fullmatch(r"cli_[a-zA-Z0-9]+", app):
        raise SystemExit("Configure lark-cli first.")
    print(f"Active app: {app}")
    owner = input("Your open_id for this app (ou_...): ").strip()
    chat = input("Your private bot chat_id (oc_...): ").strip()
    if not re.fullmatch(r"ou_[a-zA-Z0-9_-]+", owner) or not re.fullmatch(
        r"oc_[a-zA-Z0-9_-]+", chat
    ):
        raise SystemExit("Invalid ID format. No files changed.")
    if input("Confirm this is your own private bot chat. Type YES: ") != "YES":
        raise SystemExit("No files changed.")
    BASE.mkdir(mode=0o700, exist_ok=True)
    BASE.chmod(0o700)
    TEST.mkdir(mode=0o700, exist_ok=True)
    for key, value in {"app_id": app, "owner": owner, "chat": chat}.items():
        file = BASE / key
        file.write_text(value + "\n")
        file.chmod(0o600)
    print("Saved local binding. Start with python3 pilot.py.")


if __name__ == "__main__":
    configure()
