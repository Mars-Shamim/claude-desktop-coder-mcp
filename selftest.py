#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end self-test for CodebaseMCP (stdio, Streamable HTTP, legacy SSE, Web UI APIs, terminal & hardware)."""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVER = ROOT / "codebase_mcp.py"


class Runner:
    def __init__(self):
        self.passed = 0
        self.failed = 0

    def check(self, name: str, cond: bool, detail: str = ""):
        if cond:
            self.passed += 1
        else:
            self.failed += 1
            print(f"FAIL: {name}" + (f" ({detail})" if detail else ""), file=sys.stderr)

    def eq(self, name: str, got, exp):
        self.check(name, got == exp, f"got={got!r}, expected={exp!r}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def rpc_call(proc: subprocess.Popen, mid: int, method: str, params=None) -> dict:
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    while True:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"EOF waiting for response to {method}")
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if obj.get("id") == mid:
            return obj


def tool_call(proc: subprocess.Popen, mid: int, name: str, args=None) -> tuple[bool, str]:
    r = rpc_call(proc, mid, "tools/call", {"name": name, "arguments": args or {}})
    if "error" in r:
        return True, json.dumps(r["error"])
    res = r["result"]
    txt = "\n".join(c.get("text", "") for c in res.get("content", []))
    return bool(res.get("isError")), txt


def http_req(url: str, method: str = "GET", body=None, token: str = "", headers=None):
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")


def make_sample_repo(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text(
        '"""Sample app module."""\n\n'
        "def authenticate_user(username: str, secret: str) -> bool:\n"
        '    """Verify user credentials."""\n'
        '    return username == "admin" and len(secret) >= 4\n\n'
        "class OrderService:\n"
        "    def create_order(self, item_id: int) -> dict:\n"
        '        return {"item_id": item_id, "status": "created"}\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Sample Repo\n\nTest codebase.\n", encoding="utf-8")
    (repo / "sub").mkdir(exist_ok=True)
    (repo / "sub" / "helper.js").write_text(
        "function formatCurrency(amount) {\n  return '$' + amount.toFixed(2);\n}\n",
        encoding="utf-8",
    )


def main():
    R = Runner()
    with tempfile.TemporaryDirectory(prefix="cbmcp_test_") as td:
        tmp = Path(td)
        home = tmp / "home"
        repo = tmp / "repo"
        make_sample_repo(repo)
        env = dict(os.environ)
        env["CBMCP_HOME"] = str(home)

        # 1. CLI flags
        p_help = subprocess.run([sys.executable, str(SERVER), "--help"], capture_output=True, text=True, env=env)
        R.eq("cli --help exit", p_help.returncode, 0)
        R.check("cli --help output", "CodebaseMCP" in p_help.stdout)

        p_tok = subprocess.run([sys.executable, str(SERVER), "--print-token"], capture_output=True, text=True, env=env)
        R.eq("cli --print-token exit", p_tok.returncode, 0)
        tok1 = p_tok.stdout.strip()
        R.check("token non-empty", len(tok1) >= 20)

        p_rot = subprocess.run([sys.executable, str(SERVER), "--rotate-token"], capture_output=True, text=True, env=env)
        R.eq("cli --rotate-token exit", p_rot.returncode, 0)
        tok2 = p_rot.stdout.strip()
        R.check("token rotated", tok2 and tok2 != tok1)

        p_call = subprocess.run(
            [sys.executable, str(SERVER), "--project", f"demo={repo}", "--call", "search_code", '{"query":"authenticate"}'],
            capture_output=True, text=True, env=env,
        )
        R.eq("cli --call exit", p_call.returncode, 0)
        R.check("cli --call finds symbol", "authenticate_user" in p_call.stdout)

        # 2. Stdio MCP transport + all tool groups
        proc = subprocess.Popen(
            [sys.executable, str(SERVER), "--project", f"demo={repo}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env,
        )
        try:
            init = rpc_call(proc, 1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
            R.eq("stdio init version", init["result"]["protocolVersion"], "2025-06-18")
            R.check("stdio init instructions", "get_context" in init["result"]["instructions"])
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.flush()

            ping = rpc_call(proc, 2, "ping")
            R.eq("stdio ping", ping["result"], {})

            tl = rpc_call(proc, 3, "tools/list")
            tnames = {t["name"] for t in tl["result"]["tools"]}
            R.eq("stdio tools count", len(tnames), 58)
            for req_t in ("get_context", "search_code", "find_references", "get_diagnostics",
                          "git_status", "git_diff", "git_log", "git_commit", "web_fetch",
                          "term_open", "hardware_info", "checkpoint", "handoff_get"):
                R.check(f"tool listed: {req_t}", req_t in tnames)

            # Index & Search
            err, txt = tool_call(proc, 4, "project_reindex", {"project": "demo", "force": True, "wait": True})
            R.check("project_reindex ok", (not err) and ("state=idle" in txt) and ("3/3" in txt), txt)

            err, txt = tool_call(proc, 5, "get_context", {"project": "demo", "query": "authenticate user"})
            R.check("get_context ok", not err and "authenticate_user" in txt, txt)

            err, txt = tool_call(proc, 6, "find_symbol", {"project": "demo", "name": "OrderService"})
            R.check("find_symbol ok", not err and "OrderService" in txt, txt)

            err, txt = tool_call(proc, 60, "find_references", {"project": "demo", "name": "authenticate_user"})
            R.check("find_references ok", not err and "app.py:3 [def]" in txt, txt)

            err, txt = tool_call(proc, 61, "get_diagnostics", {"project": "demo", "paths": ["app.py"]})
            R.check("get_diagnostics ok", not err and "ALL PASSED" in txt, txt)

            err, txt = tool_call(proc, 7, "file_outline", {"project": "demo", "path": "app.py"})
            R.check("file_outline ok", not err and "create_order" in txt, txt)

            err, txt = tool_call(proc, 8, "grep", {"project": "demo", "pattern": "formatCurrency"})
            R.check("grep ok", not err and "sub/helper.js" in txt, txt)

            # File read / write / edit / history / undo
            err, txt = tool_call(proc, 9, "read_file", {"project": "demo", "path": "app.py", "start_line": 1, "end_line": 5})
            R.check("read_file ok", not err and "authenticate_user" in txt, txt)

            err, txt = tool_call(proc, 10, "write_file", {"project": "demo", "path": "new_mod.py", "content": "x = 1\n"})
            R.check("write_file ok", not err and (repo / "new_mod.py").is_file(), txt)

            err, txt = tool_call(proc, 11, "edit_file", {"project": "demo", "path": "new_mod.py", "old_text": "x = 1", "new_text": "x = 42"})
            R.check("edit_file ok", not err and "x = 42" in (repo / "new_mod.py").read_text(), txt)

            err, txt = tool_call(proc, 12, "undo", {})
            R.check("undo edit_file ok", not err and "x = 1" in (repo / "new_mod.py").read_text(), txt)

            err, txt = tool_call(proc, 13, "edit_history", {"limit": 5})
            R.check("edit_history ok", not err and "new_mod.py" in txt, txt)

            # Shell & background process
            err, txt = tool_call(proc, 14, "run_command", {"project": "demo", "command": "echo HELLO_CBMCP"})
            R.check("run_command ok", not err and "HELLO_CBMCP" in txt, txt)

            err, txt = tool_call(proc, 15, "bg_start", {
                "project": "demo",
                "command": f'"{sys.executable}" -c "import time; print(\'BG_READY\', flush=True); time.sleep(5)"',
            })
            R.check("bg_start ok", not err and "p1" in txt, txt)
            time.sleep(0.5)
            err, txt = tool_call(proc, 16, "bg_output", {"id": "p1"})
            R.check("bg_output ok", not err and "BG_READY" in txt, txt)
            err, txt = tool_call(proc, 17, "bg_stop", {"id": "p1"})
            R.check("bg_stop ok", not err and "stopped" in txt, txt)

            # Interactive terminal tools
            err, txt = tool_call(proc, 18, "term_open", {"project": "demo", "title": "test-term"})
            R.check("term_open ok", not err and "Opened terminal t1" in txt, txt)
            err, txt = tool_call(proc, 19, "term_send", {"id": "t1", "text": "echo TERM_TOOL_OK", "wait_ms": 2500})
            R.check("term_send ok", not err and "TERM_TOOL_OK" in txt, txt)
            err, txt = tool_call(proc, 20, "term_list", {})
            R.check("term_list ok", not err and "t1:" in txt, txt)
            err, txt = tool_call(proc, 21, "term_close", {"id": "t1"})
            R.check("term_close ok", not err and "Closed" in txt, txt)

            # Hardware / serial tools
            err, txt = tool_call(proc, 22, "hardware_info", {"project": "demo"})
            R.check("hardware_info ok", not err and "== serial ports ==" in txt and "== toolchains on PATH ==" in txt, txt)
            err, txt = tool_call(proc, 23, "serial_list", {})
            R.check("serial_list ok", not err and "No open serial monitors" in txt, txt)
            err, txt = tool_call(proc, 24, "serial_open", {"port": "COM250_NONEXISTENT"})
            R.check("serial_open bad port returns ToolError", err and "Cannot open" in txt, txt)

            # Notes / Plan / Tasks / Checkpoint / Handoff
            err, txt = tool_call(proc, 25, "note_save", {"project": "demo", "kind": "decision", "title": "Use SQLite", "body": "Zero deps", "pinned": True})
            R.check("note_save ok", not err and "Saved note #" in txt, txt)
            err, txt = tool_call(proc, 26, "note_search", {"project": "demo", "query": "SQLite"})
            R.check("note_search ok", not err and "Use SQLite" in txt, txt)
            err, txt = tool_call(proc, 27, "plan_set", {"project": "demo", "plan": "# Goal\nShip v1"})
            R.check("plan_set ok", not err, txt)
            err, txt = tool_call(proc, 270, "plan_set", {"project": "demo", "plan": "# Goal\nShip v2"})
            R.check("plan_set rev ok", not err, txt)
            err, txt = tool_call(proc, 28, "task_upsert", {"project": "demo", "tasks": [{"title": "Verify HTTP", "status": "doing"}]})
            R.check("task_upsert ok", not err and "Verify HTTP" in txt, txt)
            err, txt = tool_call(proc, 29, "checkpoint", {"project": "demo", "summary": "Stdio tests done", "next_steps": "Run HTTP tests"})
            R.check("checkpoint ok", not err and "Checkpoint #" in txt, txt)
            err, txt = tool_call(proc, 30, "handoff_get", {"project": "demo"})
            R.check("handoff_get ok", not err and "Ship v2" in txt and "Stdio tests done" in txt, txt)
            err, txt = tool_call(proc, 31, "system_info", {})
            R.check("system_info ok", not err and "Python:" in txt, txt)
            err, txt = tool_call(proc, 32, "project_overview", {"project": "demo"})
            R.check("project_overview ok", not err and "OrderService" in txt or "app.py" in txt, txt)
            err, txt = tool_call(proc, 33, "list_dir", {"project": "demo"})
            R.check("list_dir ok", not err and "app.py" in txt, txt)
            err, txt = tool_call(proc, 34, "glob", {"project": "demo", "pattern": "**/*.js"})
            R.check("glob ok", not err and "sub/helper.js" in txt, txt)
            err, txt = tool_call(proc, 35, "delete_path", {"project": "demo", "path": "new_mod.py"})
            R.check("delete_path ok", not err and not (repo / "new_mod.py").exists(), txt)
            err, txt = tool_call(proc, 36, "undo", {})
            R.check("undo delete ok", not err and (repo / "new_mod.py").exists(), txt)

            if shutil.which("git"):
                subprocess.run(["git", "init"], cwd=str(repo), capture_output=True)
                subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), capture_output=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), capture_output=True)
                err, txt = tool_call(proc, 37, "git_commit", {"project": "demo", "all": True, "message": "init"})
                R.check("git_commit ok", not err and "init" in txt, txt)
                (repo / "app.py").write_text((repo / "app.py").read_text() + "\n# change\n", encoding="utf-8")
                err, txt = tool_call(proc, 38, "git_status", {"project": "demo"})
                R.check("git_status ok", not err and "app.py" in txt, txt)
                err, txt = tool_call(proc, 39, "git_diff", {"project": "demo"})
                R.check("git_diff ok", not err and "+# change" in txt, txt)
                err, txt = tool_call(proc, 40, "git_log", {"project": "demo", "limit": 5})
                R.check("git_log ok", not err and "init" in txt, txt)
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)

        # 2b. --read-only enforcement
        ro_proc = subprocess.Popen(
            [sys.executable, str(SERVER), "--read-only", "--project", f"demo={repo}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env,
        )
        try:
            rpc_call(ro_proc, 1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
            ro_tl = rpc_call(ro_proc, 2, "tools/list")
            ro_names = {t["name"] for t in ro_tl["result"]["tools"]}
            R.check("read-only hides write_file", "write_file" not in ro_names)
            R.check("read-only hides run_command", "run_command" not in ro_names)
            R.check("read-only keeps read_file", "read_file" in ro_names)
        finally:
            ro_proc.stdin.close()
            ro_proc.wait(timeout=10)

        # 3. HTTP + Streamable HTTP (/mcp) + Legacy SSE (/sse) + Web UI APIs
        port = free_port()
        http_proc = subprocess.Popen(
            [sys.executable, str(SERVER), "--transport", "http", "--host", "127.0.0.1", "--port", str(port),
             "--project", f"demo={repo}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            # Wait for /health
            ready = False
            for _ in range(50):
                try:
                    st, _, body = http_req(f"{base}/health")
                    if st == 200 and '"ok":true' in body:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.1)
            R.check("http server ready", ready)

            st, _, _ = http_req(f"{base}/api/info")
            R.eq("auth rejects missing token", st, 401)

            st, _, ui_html = http_req(f"{base}/")
            R.eq("GET / serves UI", st, 200)
            R.check("UI contains brand title", "Claude Desktop Coder MCP" in ui_html or "CodebaseMCP" in ui_html)

            st, _, status_page = http_req(f"{base}/status", token=tok2)
            R.eq("GET /status", st, 200)
            R.check("/status lists 58 tools", "58 tools" in status_page, status_page)

            # web_fetch against local HTTP server
            wf_out = subprocess.run(
                [sys.executable, str(SERVER), "--project", f"demo={repo}", "--call", "web_fetch",
                 json.dumps({"url": f"{base}/status?token={tok2}"})],
                capture_output=True, text=True, env=env,
            )
            R.eq("web_fetch exit", wf_out.returncode, 0)
            R.check("web_fetch extracts text", "CodebaseMCP" in wf_out.stdout, wf_out.stdout)

            # Streamable HTTP /mcp
            st, hdrs, mcp_init = http_req(
                f"{base}/mcp", method="POST", token=tok2,
                body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            R.eq("POST /mcp initialize", st, 200)
            R.check("Mcp-Session-Id header present", any(k.lower() == "mcp-session-id" for k in hdrs))

            st, _, mcp_call = http_req(
                f"{base}/mcp", method="POST", token=tok2,
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "search_code", "arguments": {"project": "demo", "query": "OrderService"}}},
            )
            R.eq("POST /mcp tools/call", st, 200)
            R.check("POST /mcp result", "OrderService" in mcp_call, mcp_call)

            # Legacy SSE (/sse + /messages)
            sse_req = urllib.request.Request(f"{base}/sse?token={tok2}")
            sse_resp = urllib.request.urlopen(sse_req, timeout=10)
            try:
                ev_lines = []
                endpoint_url = None
                for _ in range(10):
                    ln = sse_resp.readline().decode("utf-8", "replace").rstrip("\r\n")
                    ev_lines.append(ln)
                    if ln.startswith("data: /messages?"):
                        endpoint_url = base + ln[len("data: "):]
                        break
                R.check("SSE endpoint event", bool(endpoint_url), repr(ev_lines))

                st, _, _ = http_req(
                    endpoint_url, method="POST", token=tok2,
                    body={"jsonrpc": "2.0", "id": 99, "method": "ping"},
                )
                R.eq("POST /messages accepted", st, 202)

                got_pong = False
                for _ in range(10):
                    ln = sse_resp.readline().decode("utf-8", "replace").rstrip("\r\n")
                    if '"id": 99' in ln or '"id":99' in ln:
                        got_pong = True
                        break
                R.check("SSE received ping response", got_pong)
            finally:
                sse_resp.close()

            # Web UI JSON APIs
            st, _, ci_txt = http_req(f"{base}/api/connect_info", token=tok2)
            R.eq("GET /api/connect_info", st, 200)
            ci = json.loads(ci_txt)
            R.eq("connect_info http_url", ci["http_url"], f"http://127.0.0.1:{port}/mcp")

            st, _, dash_txt = http_req(f"{base}/api/dash?project=demo", token=tok2)
            R.eq("GET /api/dash", st, 200)
            dash = json.loads(dash_txt)
            R.check("dash has plan & tasks", dash["plan"] is not None and len(dash["tasks"]) >= 1)

            st, _, rev_txt = http_req(f"{base}/api/rev?project=demo", token=tok2)
            R.eq("GET /api/rev", st, 200)
            R.check("rev present", "rev" in json.loads(rev_txt))

            st, _, tree_txt = http_req(f"{base}/api/tree?project=demo", token=tok2)
            R.eq("GET /api/tree", st, 200)
            R.check("tree has app.py", any(e["name"] == "app.py" for e in json.loads(tree_txt)["entries"]))

            st, _, fg_txt = http_req(f"{base}/api/file?project=demo&path=app.py", token=tok2)
            R.eq("GET /api/file", st, 200)
            fg = json.loads(fg_txt)
            R.check("file content ok", "authenticate_user" in fg["content"])

            st, _, _ = http_req(
                f"{base}/api/file?project=demo", method="PUT", token=tok2,
                body={"path": "ui_created.txt", "content": "hello ui\n"},
            )
            R.eq("PUT /api/file", st, 200)
            R.check("PUT wrote file", (repo / "ui_created.txt").read_text() == "hello ui\n")

            st, _, _ = http_req(
                f"{base}/api/file?project=demo", method="PUT", token=tok2,
                body={"path": "ui_created.txt", "content": "stale\n", "mtime_ns": "1"},
            )
            R.eq("PUT /api/file stale mtime returns 409", st, 409)

            st, _, nr_txt = http_req(f"{base}/api/note_revisions?project=demo&id={dash['plan']['id']}", token=tok2)
            R.eq("GET /api/note_revisions", st, 200)
            R.check("note_revisions has prior plan", len(json.loads(nr_txt)["revisions"]) >= 1)

            st, _, call_txt = http_req(
                f"{base}/api/call?project=demo", method="POST", token=tok2,
                body={"name": "task_list", "args": {}},
            )
            R.eq("POST /api/call", st, 200)
            R.check("/api/call task_list", "Verify HTTP" in json.loads(call_txt)["text"])

            # Terminal Dock APIs (/api/term/*)
            st, _, tn_txt = http_req(
                f"{base}/api/term/new", method="POST", token=tok2,
                body={"project": "demo", "cols": 100, "rows": 24},
            )
            R.eq("POST /api/term/new", st, 200)
            tid = json.loads(tn_txt)["id"]

            st, _, _ = http_req(
                f"{base}/api/term/write", method="POST", token=tok2,
                body={"id": tid, "data": "echo UI_TERM_OK\r"},
            )
            R.eq("POST /api/term/write", st, 200)

            collected = b""
            offset = 0
            for _ in range(15):
                st, _, tr_txt = http_req(f"{base}/api/term/read?id={tid}&since={offset}&wait=0.4", token=tok2)
                if st == 200:
                    tr = json.loads(tr_txt)
                    if tr["data"]:
                        collected += base64.b64decode(tr["data"])
                    offset = tr["offset"]
                    if b"UI_TERM_OK" in collected:
                        break
            R.check("GET /api/term/read got output", b"UI_TERM_OK" in collected, repr(collected))

            st, _, _ = http_req(f"{base}/api/term/resize", method="POST", token=tok2, body={"id": tid, "cols": 80, "rows": 20})
            R.eq("POST /api/term/resize", st, 200)

            st, _, _ = http_req(f"{base}/api/term/close", method="POST", token=tok2, body={"id": tid})
            R.eq("POST /api/term/close", st, 200)
        finally:
            http_proc.terminate()
            try:
                http_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                http_proc.kill()
                http_proc.wait(timeout=5)

    # 4. Optional JS syntax check for codebase_ui.html when node is available
    node = shutil.which("node")
    if node:
        js_chk = subprocess.run(
            [node, "-e",
             "const fs=require('fs'),h=fs.readFileSync(process.argv[1],'utf8'),"
             "m=h.match(/<script>([\\s\\S]*?)<\\/script>/);new Function(m[1]);",
             str(ROOT / "codebase_ui.html")],
            capture_output=True, text=True,
        )
        R.eq("codebase_ui.html JS syntax", js_chk.returncode, 0)

    print(f"selftest: {R.passed} passed, {R.failed} failed")
    sys.exit(1 if R.failed else 0)


if __name__ == "__main__":
    main()
