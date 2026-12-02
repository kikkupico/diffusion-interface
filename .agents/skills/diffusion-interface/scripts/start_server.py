#!/usr/bin/env python3
"""Start (or reuse) the Diffusion Interface server for a workspace, then print its URL."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent))

from diffusion_interface import workspace as ws  # noqa: E402


def report(server: dict, root: Path, verb: str) -> None:
    bridge = shlex.join(["python3", str(SCRIPT_DIR / "agent_bridge.py"), "--workspace", str(root)])
    print(f"[Diffusion Interface] {verb} server (PID {server.get('pid')}) at {server['url']}")
    print(f"[Diffusion Interface] Workspace: {root}")
    print(f"[Diffusion Interface] Bridge: {bridge}")


def stop(server: dict, root: Path) -> bool:
    """Stop this workspace's server. Only a PID the live server itself reports is ever signalled."""
    identity = ws.probe(server["url"]) or {}
    pid = identity.get("pid")
    if identity.get("workspace") != str(root) or not isinstance(pid, int) or pid != server.get("pid"):
        print(f"[Diffusion Interface] Can't safely identify the server at {server['url']}; "
              f"stop it yourself (PID {server.get('pid')}) and run this again.", file=sys.stderr)
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            print(f"[Diffusion Interface] Stopped server (PID {pid})")
            return True
        except PermissionError:
            break
        time.sleep(0.2)
    print(f"[Diffusion Interface] Server (PID {pid}) did not stop within 10s.", file=sys.stderr)
    return False


def main() -> int:
    if sys.argv[1:2] == ["--serve"]:  # the detached child
        from diffusion_interface.server import main as serve
        serve(sys.argv[2:])
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", help="Folder to work in (default: git root of the current directory)")
    parser.add_argument("--port", type=int, help="Require this port (default: last used, else first free from 8765)")
    parser.add_argument("--host", default=None, help="Address to bind (default: 127.0.0.1)")
    parser.add_argument("--lan", action="store_true", help="Bind to 0.0.0.0 so phones on the network can connect")
    parser.add_argument("--git-exclude", action="store_true", help="Add .diffusion-interface/ to the repo's .git/info/exclude")
    parser.add_argument("--restart", action="store_true",
                        help="Stop this workspace's running server first, e.g. to load updated code or change --port/--lan")
    parser.add_argument("--open-browser", dest="browser", action="store_true", default=True)
    parser.add_argument("--no-browser", dest="browser", action="store_false")
    args = parser.parse_args()

    root = ws.resolve_workspace(args.workspace)
    host = args.host or ("0.0.0.0" if args.lan else None)

    if args.git_exclude:
        ws.ensure_git_excluded(root)

    server = ws.find_server(root)
    if server and args.restart:
        if not stop(server, root):
            return 1
        server = None
    if server:
        report(server, root, "Reusing")
        body = json.dumps({"agent_name": os.environ.get("DIFFUSION_INTERFACE_AGENT_NAME", "Agent"), "mode": "agent_bridge"})
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"{server['url']}/api/agent/heartbeat", data=body.encode(),
                headers={"Content-Type": "application/json", ws.BRIDGE_HEADER: "1"}, method="POST"), timeout=5).close()
        except OSError:
            pass
        for flag, wanted, actual in (("--port", args.port, server["port"]), ("--host/--lan", host, server.get("host"))):
            if wanted is not None and wanted != actual:
                print(f"[Diffusion Interface] Note: {flag} ignored (running on {actual}). "
                      "To change it, run again with --restart.")
    else:
        ws.state_dir(root).mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(Path(__file__).resolve()), "--serve", "--workspace", str(root), "--agent-connected"]
        if host:
            cmd += ["--host", host]
        if args.port is not None:
            cmd += ["--port", str(args.port)]
        log_path = ws.state_dir(root) / "server.log"
        with log_path.open("w") as log:
            child = subprocess.Popen(cmd, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
        deadline = time.time() + 15
        while time.time() < deadline:
            server = ws.find_server(root)
            if server:
                break
            if child.poll() is not None:
                # It may have lost a race to another launcher for this workspace.
                time.sleep(0.5)
                server = ws.find_server(root)
                break
            time.sleep(0.2)
        if not server:
            print(f"[Diffusion Interface] Server failed to start; see {log_path}", file=sys.stderr)
            print(log_path.read_text(errors="replace")[-1500:], file=sys.stderr)
            return 1
        report(server, root, "Started")

    if args.browser:
        webbrowser.open(server["url"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
