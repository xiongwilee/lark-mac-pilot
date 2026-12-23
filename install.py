import os
import plistlib
import subprocess
import sys
from pathlib import Path

from pilot import BASE, HOME

for filename in ("app_id", "owner", "chat"):
    path = BASE / filename
    if not path.is_file() or not path.read_text().strip():
        sys.exit("Run python3 configure.py before installation.")
name = "local.mac-pilot"
domain = f"gui/{os.getuid()}"
plist = HOME / "Library/LaunchAgents" / f"{name}.plist"
plist.parent.mkdir(exist_ok=True, parents=True)
data = dict(
    Label=name,
    ProgramArguments=[
        sys.executable,
        "-u",
        str(Path(__file__).resolve().with_name("pilot.py")),
    ],
    EnvironmentVariables=dict(
        PATH=f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        LANG="en_US.UTF-8",
    ),
    RunAtLoad=True,
    KeepAlive=True,
    ThrottleInterval=15,
    StandardErrorPath=str(BASE / "service.log"),
    StandardOutPath=str(BASE / "service.log"),
)
subprocess.run(["launchctl", "bootout", domain + "/" + name], stderr=subprocess.DEVNULL)
plist.write_bytes(plistlib.dumps(data))
subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
