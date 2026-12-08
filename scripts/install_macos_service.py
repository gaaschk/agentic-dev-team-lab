#!/usr/bin/env python3
"""Install a boot-time launchd service; invoked as the ordinary mini user, never root."""

import getpass
import json
import os
from pathlib import Path
import plistlib
import pwd
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

LABEL = "com.gaasch.agentic-dev-team"
ROOT = Path(__file__).resolve().parents[1]


def service_plist(root, home, username):
    root, home = Path(root).resolve(), Path(home).resolve()
    config = home / "Library/Application Support/AgenticDevTeam/service.json"
    logs = home / "Library/Logs/AgenticDevTeam"
    return {
        "Label": LABEL,
        "UserName": username,
        "WorkingDirectory": str(root),
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", str(root / ".venv/bin/python"),
                             "-B", "-u", str(root / "scripts/serve.py"), "--config", str(config)],
        "EnvironmentVariables": {"HOME": str(home),
                                 "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 15,
        "Umask": 0o077,
        "StandardOutPath": str(logs / "service.log"),
        "StandardErrorPath": str(logs / "service-error.log"),
    }


def write_config(path, url, key):
    endpoint = urlsplit(url)
    if endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password:
        raise ValueError("Router URL must be HTTP(S), with no credentials in the URL.")
    if not key.strip():
        raise ValueError("Router API key cannot be empty.")
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Configuration cannot be a symlink.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".service-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({"SMART_ROUTER_URL": url, "SMART_ROUTER_API_KEY": key,
                       "DEFAULT_MODEL": "smart-auto", "LAB_BIND_HOST": "127.0.0.1",
                       "LAB_PORT": "5050"}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    if sys.platform != "darwin" or os.getuid() == 0:
        raise SystemExit("Run this on the Mac mini as your normal user, without sudo. It requests sudo when needed.")
    home = Path.home()
    config = home / "Library/Application Support/AgenticDevTeam/service.json"
    logs = home / "Library/Logs/AgenticDevTeam"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    python = ROOT / ".venv/bin/python"
    if not python.exists():
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
    subprocess.run([str(python), "-m", "pip", "install", "-r", str(ROOT / "requirements-web.txt")], check=True)
    if not config.exists():
        url = os.environ.get("SMART_ROUTER_URL") or input("Smart AI Router URL reachable from the mini: ").strip()
        key = os.environ.get("SMART_ROUTER_API_KEY") or getpass.getpass("Smart AI Router API key (hidden): ")
        write_config(config, url, key)
    # Validate private settings and imports before touching the installed service.
    subprocess.run([str(python), str(ROOT / "scripts/serve.py"), "--config", str(config), "--check"], check=True)
    destination = f"/Library/LaunchDaemons/{LABEL}.plist"
    plist = service_plist(ROOT, home, pwd.getpwuid(os.getuid()).pw_name)
    with tempfile.TemporaryDirectory(prefix="adt-service-") as tmp:
        path = Path(tmp) / f"{LABEL}.plist"
        path.write_bytes(plistlib.dumps(plist))
        subprocess.run(["/usr/bin/sudo", "-v"], check=True)
        subprocess.run(["/usr/bin/sudo", "/bin/launchctl", "bootout", f"system/{LABEL}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["/usr/bin/sudo", "/usr/bin/install", "-o", "root", "-g", "wheel", "-m", "644",
                        str(path), destination], check=True)
        subprocess.run(["/usr/bin/sudo", "/bin/launchctl", "bootstrap", "system", destination], check=True)
    print("Installed boot-time service. It runs as your user; logs: " + str(logs))
    print("Check: sudo launchctl print system/" + LABEL)
    print("From your MacBook: ssh -N -L 5050:127.0.0.1:5050 kevingaasch@192.168.4.23")


if __name__ == "__main__":
    main()
