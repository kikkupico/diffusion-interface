#!/usr/bin/env python3
"""Start (or reuse) the Diffusion Interface server for a workspace, then print its URL."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
EMACS_DIR = SCRIPT_DIR.parent / "emacs"
sys.path.insert(0, str(SCRIPT_DIR.parent))

from diffusion_interface import workspace as ws  # noqa: E402


def lan_address() -> str:
    """This machine's address on the local network (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET: only picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return "<this-machine-ip>"


def report(server: dict, root: Path, verb: str) -> None:
    bridge = shlex.join(["python3", str(SCRIPT_DIR / "agent_bridge.py"), "--workspace", str(root)])
    print(f"[Diffusion Interface] {verb} server (PID {server.get('pid')}) at {server['url']}")
    print(f"[Diffusion Interface] Workspace: {root}")
    print(f"[Diffusion Interface] Bridge: {bridge}")
    token = ws.read_server_info(root).get("token")
    if token:
        print(f"[Diffusion Interface] Other devices need this private link (it holds the access token): "
              f"http://{lan_address()}:{server['port']}/?token={token}")
    print(f"[Diffusion Interface] It keeps running in the background; stop it with: "
          f"{shlex.join(['bash', str(SCRIPT_DIR / 'start_server.sh'), '--stop', '--workspace', str(root)])}")


def _lisp_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def emacs_expr(url: str, fmt: str) -> str:
    """Elisp that loads this skill's diffusion.el (always this copy, even over an older one) and opens the page."""
    return (
        f"(progn (load {_lisp_string(str(EMACS_DIR / 'diffusion'))} nil t)"
        f" (setq diffusion-format (quote {fmt}))"
        f" (diffusion {_lisp_string(url)})"
        " (select-frame-set-input-focus (selected-frame)))"
    )


def _emacs_binary() -> str | None:
    found = shutil.which("emacs")
    if found:
        return found
    mac_app = Path("/Applications/Emacs.app/Contents/MacOS/Emacs")
    return str(mac_app) if mac_app.exists() else None


def open_emacs(url: str, fmt: str) -> bool:
    """Open the page in Emacs: in a running Emacs through emacsclient if there is one, else in a new Emacs."""
    expr = emacs_expr(url, fmt)
    client = shutil.which("emacsclient")
    if client:
        try:
            probe = subprocess.run(
                [client, "-e", "(let (g) (dolist (f (frame-list)) (when (display-graphic-p f) (setq g t))) g)"],
                capture_output=True, text=True, timeout=5)
            if probe.returncode == 0:  # an Emacs server is running
                # A daemon with no graphical frame gets one (-c); otherwise use the frame the user is in.
                cmd = [client, "-n"] + ([] if probe.stdout.strip() == "t" else ["-c"]) + ["-e", expr]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                if res.returncode == 0:
                    print(f"[Diffusion Interface] Opened in Emacs (running server), editing as {fmt}")
                    return True
                print(f"[Diffusion Interface] emacsclient failed: {(res.stderr or res.stdout).strip()}", file=sys.stderr)
        except (OSError, subprocess.TimeoutExpired):
            pass
    emacs = _emacs_binary()
    if emacs:
        with tempfile.TemporaryFile() as err_file:
            child = subprocess.Popen([emacs, "--eval", expr], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=err_file, start_new_session=True)
            try:
                child.wait(timeout=3)  # a terminal-only Emacs with no tty, or no display, exits at once
            except subprocess.TimeoutExpired:
                print(f"[Diffusion Interface] Opened in a new Emacs, editing as {fmt}")
                return True
            err_file.seek(0)
            err = err_file.read().decode(errors="replace").strip()
        if child.returncode == 0:
            return True
        print(f"[Diffusion Interface] Emacs exited: {err[-300:]}", file=sys.stderr)
    print("[Diffusion Interface] Couldn't open Emacs. In Emacs, run M-: and paste:", file=sys.stderr)
    print(f"  {expr}", file=sys.stderr)
    return False


TMUX_SPLITS = {"above": ["-v", "-b"], "below": ["-v"], "left": ["-h", "-b"], "right": ["-h"]}


def open_emacs_terminal(url: str, fmt: str, split: str = "above") -> bool:
    """Open the page in a terminal Emacs (emacs -nw): in a new tmux pane split from this one when run inside tmux."""
    emacs = _emacs_binary()
    if not emacs:
        print("[Diffusion Interface] Emacs isn't installed (no emacs on PATH).", file=sys.stderr)
        return False
    cmd = shlex.join([emacs, "-nw", "--eval", emacs_expr(url, fmt)])
    tmux = shutil.which("tmux")
    if tmux and os.environ.get("TMUX"):
        target = ["-t", os.environ["TMUX_PANE"]] if os.environ.get("TMUX_PANE") else []
        res = subprocess.run([tmux, "split-window", *TMUX_SPLITS[split], *target, "-c", os.getcwd(), cmd],
                             capture_output=True, text=True, timeout=15)
        if res.returncode == 0:
            print(f"[Diffusion Interface] Opened terminal Emacs in a new tmux pane {split} this one, editing as {fmt}"
                  if split in ("above", "below") else
                  f"[Diffusion Interface] Opened terminal Emacs in a new tmux pane to the {split}, editing as {fmt}")
            return True
        print(f"[Diffusion Interface] tmux split-window failed: {res.stderr.strip()}", file=sys.stderr)
    else:
        print("[Diffusion Interface] Not running inside tmux, so terminal Emacs can't be opened in a pane.",
              file=sys.stderr)
    print("[Diffusion Interface] Run this in a terminal to open the page in terminal Emacs:", file=sys.stderr)
    print(f"  {cmd}", file=sys.stderr)
    return False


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
    parser.add_argument("--stop", action="store_true", help="Stop this workspace's running server and exit")
    parser.add_argument("--restart", action="store_true",
                        help="Stop this workspace's running server first, e.g. to load updated code or change --port/--lan")
    parser.add_argument("--ui", choices=("browser", "emacs"), default=os.environ.get("DIFFUSION_INTERFACE_UI", "browser"),
                        help="Where to open the page (default: browser, or $DIFFUSION_INTERFACE_UI)")
    parser.add_argument("--emacs-format", choices=("org", "markdown"),
                        default=os.environ.get("DIFFUSION_INTERFACE_EMACS_FORMAT", "org"),
                        help="With --ui emacs, the format of new documents: Org (default) or Markdown")
    parser.add_argument("--emacs-terminal", action="store_true",
                        default=os.environ.get("DIFFUSION_INTERFACE_EMACS_TERMINAL", "").lower() in ("1", "true", "yes"),
                        help="With --ui emacs, open a terminal Emacs (emacs -nw), in a split tmux pane if inside tmux")
    parser.add_argument("--tmux-split", choices=tuple(TMUX_SPLITS),
                        default=os.environ.get("DIFFUSION_INTERFACE_TMUX_SPLIT", "above"),
                        help="Where the terminal Emacs pane goes relative to this one (default: above)")
    parser.add_argument("--open-browser", dest="browser", action="store_true", default=True,
                        help="Open the page (the default)")
    parser.add_argument("--no-browser", dest="browser", action="store_false",
                        help="Don't open the page anywhere")
    args = parser.parse_args()

    root = ws.resolve_workspace(args.workspace)
    host = args.host or ("0.0.0.0" if args.lan else None)

    if args.git_exclude:
        ws.ensure_git_excluded(root)

    server = ws.find_server(root)
    if args.stop:
        if not server:
            print(f"[Diffusion Interface] No server running for {root}")
            return 0
        return 0 if stop(server, root) else 1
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

    if args.browser and args.ui == "emacs":
        if args.emacs_terminal:
            open_emacs_terminal(server["url"], args.emacs_format, args.tmux_split)
        else:
            open_emacs(server["url"], args.emacs_format)
    elif args.browser:
        webbrowser.open(server["url"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
