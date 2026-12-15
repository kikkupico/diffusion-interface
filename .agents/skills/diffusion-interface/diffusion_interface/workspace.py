"""Per-workspace paths, server discovery and git hygiene, shared by the server, launcher and bridge."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

APP_ID = "diffusion-interface"
STATE_DIR = ".diffusion-interface"
BRIDGE_HEADER = "X-Diffusion-Interface-Bridge"  # marks agent calls; web pages cannot send it cross-origin


def _git(cwd: Path, *args: str) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None


def resolve_workspace(explicit: Optional[str] = None) -> Path:
    """`explicit`, else $DIFFUSION_INTERFACE_WORKSPACE, else the git root of the cwd, else the cwd."""
    chosen = explicit or os.environ.get("DIFFUSION_INTERFACE_WORKSPACE")
    if chosen:
        path = Path(chosen).expanduser().resolve()
        if not path.is_dir():
            raise SystemExit(f"[Diffusion Interface] Workspace does not exist: {path}")
        return path
    cwd = Path.cwd().resolve()
    res = _git(cwd, "rev-parse", "--show-toplevel")
    if res and res.returncode == 0 and res.stdout.strip():
        return Path(res.stdout.strip()).resolve()
    return cwd


def state_dir(workspace: Path) -> Path:
    return workspace / STATE_DIR


def server_file(workspace: Path) -> Path:
    return state_dir(workspace) / "server.json"


def read_server_info(workspace: Path) -> Dict[str, Any]:
    try:
        info = json.loads(server_file(workspace).read_text(encoding="utf-8"))
        return info if isinstance(info, dict) and isinstance(info.get("port"), int) else {}
    except (OSError, ValueError):
        return {}


def write_server_info(workspace: Path, info: Dict[str, Any]) -> None:
    target = server_file(workspace)
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(info, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)  # it may hold the LAN access token
    os.replace(tmp, target)


def probe(url: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    """The identity of the Diffusion Interface server at `url`; None for anything else that happens to answer."""
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/identity", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return data if isinstance(data, dict) and data.get("app") == APP_ID else None


def find_server(workspace: Path) -> Optional[Dict[str, Any]]:
    """The running server for this workspace ({url, host, port, ...}), verified by identity."""
    info = read_server_info(workspace)
    if not info:
        return None
    url = f"http://{local_host(info.get('host', '127.0.0.1'))}:{info['port']}"
    identity = probe(url)
    if identity and identity.get("workspace") == str(workspace):
        return {**info, "url": url}
    return None


def local_host(host: str) -> str:
    """The address to use from this machine for a server bound to `host`."""
    return "127.0.0.1" if host in ("", "0.0.0.0") else host


def port_in_use(port: int) -> bool:
    """Whether anything answers on the port. Binding alone can't tell: with SO_REUSEADDR, macOS lets a
    127.0.0.1 bind silently shadow another process's wildcard listener."""
    for addr in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((addr, port), timeout=0.5):
                return True
        except OSError:
            continue
    return False


def ensure_git_excluded(workspace: Path) -> None:
    """Ignore the state folder through the repo's local exclude file (never a tracked .gitignore)."""
    ignored = _git(workspace, "check-ignore", "-q", f"{STATE_DIR}/x")
    if ignored is None or ignored.returncode != 1:  # 0: already ignored, 128: not a git repo
        return
    res = _git(workspace, "rev-parse", "--git-path", "info/exclude")
    if not res or res.returncode != 0:
        return
    exclude = (workspace / res.stdout.strip()).resolve()
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        sep = "" if not current or current.endswith("\n") else "\n"
        with exclude.open("a", encoding="utf-8") as fh:
            fh.write(f"{sep}{STATE_DIR}/\n")
    except OSError:
        pass
