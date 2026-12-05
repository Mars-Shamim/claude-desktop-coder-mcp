#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Desktop app launcher for CodebaseMCP.
Starts (or attaches to) the local CodebaseMCP HTTP/UI server on 127.0.0.1:8765
and opens the CodebaseMCP app window without leaving a console window open.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)))
import codebase_mcp as mcp  # noqa: E402


def _server_alive(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=1.2) as r:
            return r.status == 200
    except Exception:
        return False


def _register_via_api(host: str, port: int, token: str, folder: str):
    url = f"http://{host}:{port}/api/project_add"
    data = json.dumps({"path": os.path.abspath(folder)}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="CodebaseMCP Desktop App")
    ap.add_argument("folder", nargs="?", help="Optional project folder to open/register")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--home", help="State directory (default ~/.codebase_mcp or $CBMCP_HOME)")
    args = ap.parse_args()

    if args.home:
        mcp.HOME = Path(args.home)
    if sys.stdout is None or sys.stderr is None:
        mcp.HOME.mkdir(parents=True, exist_ok=True)
        _lf = open(mcp.HOME / "desktop.log", "a", encoding="utf-8", errors="replace")
        if sys.stdout is None:
            sys.stdout = _lf
        if sys.stderr is None:
            sys.stderr = _lf
    mcp.load_config(rotate=False)

    url = f"http://{args.host}:{args.port}/?token={mcp.CFG['token']}"
    if _server_alive(args.host, args.port):
        if args.folder and os.path.isdir(args.folder):
            _register_via_api(args.host, args.port, mcp.CFG["token"], args.folder)
        mcp.open_ui(url)
        return

    mcp.db()
    mcp.prune_history()
    if args.folder and os.path.isdir(args.folder):
        try:
            mcp.register_project_arg(os.path.abspath(args.folder))
        except mcp.ToolError as e:
            mcp.log(f"folder arg: {e}")

    for n in mcp.get_projects():
        mcp.start_index(n)

    if mcp.CFG["watch_interval"] > 0:
        threading.Thread(target=mcp.watcher_loop, daemon=True).start()

    threading.Timer(0.8, mcp.open_ui, [url]).start()
    mcp.serve_http(args.host, args.port)


if __name__ == "__main__":
    main()
